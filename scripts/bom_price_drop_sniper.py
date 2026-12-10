#!/usr/bin/env python3
"""Back-on-Market (BOM) and big-price-drop sniper (2026-11-27).

An agent is most willing to talk the day a house falls out of contract and comes back, and the day its price drops hard. This script finds those
moments in the markets listed in config/sniper_targets.yaml, checks each listing against every send-time gate, and STAGES a price-free "is it still
available?" opener for the listing agent. It never sends anything: staged items wait HELD in the sender's queue until you release them.

    python scripts/bom_price_drop_sniper.py --pull [--stage-queue] [--dry-run] [--auto-release N]    pull live listings, flag, verify, report, (stage)
    python scripts/bom_price_drop_sniper.py --from-file snapshot.json [--stage-queue]                the same from a saved list (tests, another approved feed)
    python scripts/bom_price_drop_sniper.py --release-staged [today|YYYYMMDD] [--limit N]            let staged openers go (the sender still re-checks every gate)
    python scripts/bom_price_drop_sniper.py --daily on|off [--auto-release N]                        the daemon starts it once a day after 6:30 AM ET (default off)
    python scripts/bom_price_drop_sniper.py --pull --stage-queue --auto-release-clean [--limit 25] [--dry-run]    after staging, release ONLY the clean, strong ones
    python scripts/bom_price_drop_sniper.py --auto-release-clean on|off|status [--limit N]           let the daemon pass --auto-release-clean on weekdays (default off)
    python scripts/bom_price_drop_sniper.py --status                                                 the last run

What it does and does not do:
  * before the first request it reads Realtor.com's robots.txt and stops if the search endpoint is disallowed (fail closed); a 403 is honored by the
    provider (it then sends Realtor.com nothing for 12 hours);
  * it NEVER requests a photo or image URL (the photo host is never contacted); photo fields are dropped before anything is saved;
  * one request every two seconds, in sequence; a target whose state fails the send-time state gate is not pulled at all;
  * it remembers each listing's price and status in data/sniper/seen.json, so a BOM or a drop is seen the day it happens. The first day it can only use what
    the listing itself states (a pending date, an original list price); the memory fills in from the second day;
  * an opener carries no price, no offer and no number; an Indiana opener carries the statutory sentence; every gate (state, role inbox, MX, current
    brokerage, REO, already-written) runs before anything is staged;
  * the opener text is the shared Touch-1 copy (engine/free_lead_sourcing.py, loaded only when an item is built); when that module or its text is
    unavailable, or the text would fail a send gate, the sniper's own opener is used (the item's `sniper.copy` says which).
"""
from __future__ import annotations

import argparse
import importlib
import json
import re
import sys
import urllib.request
import urllib.robotparser
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import national_autopilot as na  # noqa: E402
from engine import human_copy as hc  # noqa: E402
from engine import send_state_gate as sg  # noqa: E402

CONFIG_PATH = ROOT / "config" / "sniper_targets.yaml"
SNIPER_DIR = ROOT / "data" / "sniper"
SEEN_PATH = SNIPER_DIR / "seen.json"
LAST_RUN_PATH = SNIPER_DIR / "last_run.json"
ET = na.ET
ROBOTS_URL = "https://www.realtor.com/robots.txt"
SEARCH_PATH = "/frontdoor/graphql"                        # the endpoint the provider calls
ROBOTS_AGENT = "njw-deal-desk"
KEEP_DAYS = 45
RETAIL = re.compile(r"(?i)move[- ]in[- ]ready|turn[- ]?key|fully (?:renovated|remodeled|updated|rehabbed)|newly (?:renovated|remodeled|rehabbed)|"
                    r"completely (?:renovated|remodeled|updated)|new construction|brand[- ]new")
DEFAULT_CFG = {"bom_hours": 72, "price_drop_pct": 10, "price_drop_hours": 72, "ask_min": 50000, "ask_max": 450000, "land_ask_min": 15000, "land_ask_max": 55000,
               "property_types": ["single_family", "multi_family", "duplex_triplex"], "max_candidates": 60, "verify_top": 40, "max_minutes": 40, "targets": []}
SIGNAL_BOOST = {"BOM": 100, "DROP20": 80, "DROP15": 60, "DROP10": 40, "STALE": 30}
STALE_DOM = 60                                              # days on market at which a cheap listing is "stale"
STALE_BELOW = 0.80                                          # ... and priced under this share of the same-ZIP median ($ per sq ft, or the price itself for land)


# -- config, robots, photo hygiene ---------------------------------------------------------------------------------------------------------
def load_config(path: Path | None = None) -> dict[str, Any]:
    import yaml
    raw = yaml.safe_load((path or CONFIG_PATH).read_text(encoding="utf-8")) or {}
    return {**DEFAULT_CFG, **{k: v for k, v in raw.items() if v is not None}}


def fetch_robots(timeout: float = 20) -> str:
    from core import mail
    req = urllib.request.Request(ROBOTS_URL, headers={"User-Agent": f"{ROBOTS_AGENT}/1.0"})
    with urllib.request.urlopen(req, timeout=timeout, context=mail.ssl_context()) as resp:
        return resp.read(2_000_000).decode("utf-8", "replace")


def robots_allows(robots_text: str | None, path: str = SEARCH_PATH, agent: str = ROBOTS_AGENT) -> bool:
    """True only when robots.txt could be read AND it allows `path` for this agent. Anything else (unreadable, empty) is NOT permission."""
    if not robots_text or not robots_text.strip():
        return False
    rp = urllib.robotparser.RobotFileParser()
    rp.parse(robots_text.splitlines())
    return bool(rp.can_fetch(agent, path))


_PHOTO_KEYS = ("photo", "image", "img", "thumbnail", "media")


def strip_photos(obj: Any) -> Any:
    """Drop every photo / image field and any value that points at the image host, recursively. Nothing that survives this is ever fetched."""
    if isinstance(obj, dict):
        return {k: strip_photos(v) for k, v in obj.items() if not any(w in str(k).lower() for w in _PHOTO_KEYS)}
    if isinstance(obj, list):
        return [strip_photos(v) for v in obj if not (isinstance(v, str) and "rdcpix" in v)]
    if isinstance(obj, str) and "rdcpix" in obj:
        return None
    return obj


# -- the memory (price and status from day to day) -----------------------------------------------------------------------------------------
def load_seen(path: Path | None = None) -> dict[str, dict[str, Any]]:
    raw = na.read_json(path or SEEN_PATH, {})
    return raw if isinstance(raw, dict) else {}


def save_seen(seen: dict[str, dict[str, Any]], now: datetime, path: Path | None = None) -> None:
    cutoff = na.utc_iso(now - timedelta(days=KEEP_DAYS))
    kept = {k: v for k, v in seen.items() if str(v.get("last_seen") or "") >= cutoff}
    (path or SEEN_PATH).parent.mkdir(parents=True, exist_ok=True)
    na.atomic_write_json(path or SEEN_PATH, kept)


def _dt(v: Any) -> datetime | None:
    if not v:
        return None
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def listing_key(row: dict[str, Any]) -> str:
    return str(row.get("property_id") or row.get("mls") or na.normalize_street(f"{row.get('address')} {row.get('zip')}"))


def zip_benchmarks(rows: list[dict[str, Any]]) -> dict[str, float]:
    """Median list price per sq ft for each ZIP in this pull (land: median list price), from the listings themselves: the same-ZIP benchmark."""
    import statistics
    by: dict[str, list[float]] = {}
    for r in rows:
        price, sqft, z = r.get("list_price"), r.get("sqft"), str(r.get("zip") or "")
        if not price or not z:
            continue
        if str(r.get("property_type") or "") == "land":
            by.setdefault(f"{z}:land", []).append(float(price))
        elif sqft and sqft > 300:
            by.setdefault(z, []).append(float(price) / float(sqft))
    return {k: statistics.median(v) for k, v in by.items() if len(v) >= 5}


def stale_below_benchmark(row: dict[str, Any], bench: dict[str, float] | None) -> bool:
    """60+ days on the market AND priced under 80% of the same-ZIP median (needs at least five listings in that ZIP)."""
    if not bench or (row.get("days_on_market") or 0) < STALE_DOM or not row.get("list_price"):
        return False
    z = str(row.get("zip") or "")
    if str(row.get("property_type") or "") == "land":
        ref = bench.get(f"{z}:land")
        return bool(ref and row["list_price"] <= STALE_BELOW * ref)
    ref, sqft = bench.get(z), row.get("sqft")
    return bool(ref and sqft and sqft > 300 and row["list_price"] / sqft <= STALE_BELOW * ref)


def classify(row: dict[str, Any], prev: dict[str, Any] | None, now: datetime, cfg: dict[str, Any], bench: dict[str, float] | None = None) -> list[str]:
    """The sniper signals for one listing: "BOM" (fell out of contract and is for sale again) and "DROP10" / "DROP15" / "DROP20" (priced that far under the
    highest price we know, the cut visible inside the window). Pure: reads the listing, the memory and the clock."""
    raw = row.get("raw") or {}
    status = str(row.get("status") or "").lower()
    price = row.get("list_price")
    signals: list[str] = []
    if status in ("for_sale", "active", ""):
        hours = float(cfg["bom_hours"])
        changed, pending = _dt(raw.get("last_status_change_date")), _dt(raw.get("pending_date"))
        if prev and str(prev.get("status")) in ("pending", "contingent"):
            signals.append("BOM")                              # we watched it go under contract and it is for sale again
        elif changed and pending and pending <= changed and (now - changed) <= timedelta(hours=hours) and (now - pending) <= timedelta(days=45):
            signals.append("BOM")                              # the listing itself says: went pending, then changed status inside the window
    if price and price > 0:
        candidates = [prev["peak"]] if prev and prev.get("peak") else []
        orig = row.get("original_list_price")
        if orig and 0.5 <= price / orig <= 1.0:                # a stated original price counts only when it is plausible (the provider's feed has typos)
            candidates.append(orig)
        peak = max(candidates or [0])
        if peak and price < peak:
            pct = (peak - price) / peak * 100
            recent = False
            if prev and prev.get("price") and price < prev["price"]:
                recent = True                                  # we watched the price fall since the last look
            elif prev and _dt(prev.get("changed_at")) and (now - _dt(prev["changed_at"])) <= timedelta(hours=float(cfg["price_drop_hours"])) and prev.get("price") == price:
                recent = (prev.get("peak") or 0) > price       # it fell earlier inside the window and has held
            elif not prev:
                updated = _dt(raw.get("last_update_date"))
                recent = bool(row.get("original_list_price") and updated and (now - updated) <= timedelta(hours=float(cfg["price_drop_hours"])))
            if recent and pct >= float(cfg["price_drop_pct"]):
                signals.append("DROP20" if pct >= 20 else "DROP15" if pct >= 15 else "DROP10")
    if stale_below_benchmark(row, bench) and status in ("for_sale", "active", ""):
        signals.append("STALE")
    return signals


def metrics(row: dict[str, Any], bench: dict[str, float] | None) -> dict[str, Any]:
    """The numbers behind a flag, for the report: ask, days on market, the stated original price and the cut from it (only when plausible: the feed has typos), ask per sq ft,
    and that against the same-ZIP median of this pull (ratio 0.70 = priced 30% under its ZIP). None where the listing does not state the input."""
    price, sqft, z = row.get("list_price"), row.get("sqft"), str(row.get("zip") or "")
    orig = row.get("original_list_price")
    cut = round((orig - price) / orig * 100, 1) if price and orig and 0.5 <= price / orig <= 1.0 and price < orig else None
    ppsf = round(float(price) / float(sqft), 1) if price and sqft and sqft > 300 else None
    ref = (bench or {}).get(z)
    return {"ask": price, "dom": row.get("days_on_market"), "orig": orig if cut is not None else None, "cut_pct": cut, "ppsf": ppsf,
            "zip_median_ppsf": round(ref, 1) if ref else None, "ratio": round(ppsf / ref, 2) if ppsf and ref else None}


def update_seen(seen: dict[str, dict[str, Any]], row: dict[str, Any], now: datetime) -> None:
    key = listing_key(row)
    prev = seen.get(key) or {}
    price = row.get("list_price") or prev.get("price")
    status = str(row.get("status") or "").lower() or prev.get("status")
    entry = {**prev, "price": price, "status": status, "last_seen": na.utc_iso(now), "first_seen": prev.get("first_seen") or na.utc_iso(now)}
    entry["peak"] = max([p for p in (prev.get("peak"), price) if p] or [0]) or None
    if prev and prev.get("price") != price:
        entry["changed_at"] = na.utc_iso(now)
    if status in ("pending", "contingent"):
        entry["pending_seen"] = na.utc_iso(now)
    seen[key] = entry


# -- the agent, the opener, the item --------------------------------------------------------------------------------------------------------
def agent_of(row: dict[str, Any]) -> dict[str, str]:
    """The seller agent from the listing's advertisers: name, e-mail, phone, office and broker names, office e-mail."""
    ads = (row.get("raw") or {}).get("advertisers") or []
    ad = next((a for a in ads if str(a.get("type") or "").lower() == "seller"), ads[0] if ads else {}) or {}
    office, broker = ad.get("office") or {}, ad.get("broker") or {}
    phones = [p for p in (ad.get("phones") or []) if p.get("number")]
    phone = next((p for p in phones if p.get("primary")), phones[0] if phones else {}).get("number") or ""
    digits = re.sub(r"\D", "", str(phone))[-10:]
    return {"name": str(ad.get("name") or "").strip(), "email": str(ad.get("email") or "").strip().lower(),
            "phone": f"({digits[:3]}) {digits[3:6]}-{digits[6:]}" if len(digits) == 10 else "", "office": str(office.get("name") or "").strip(),
            "office_email": str(office.get("email") or "").strip().lower(), "broker": str(broker.get("name") or "").strip()}


def shared_touch1(agent_name: str, street: str, city: str, state: str, zip_code: str, signals: list[str], *, cleared: bool = False) -> str | None:
    """The shared Touch-1 listing copy (engine/free_lead_sourcing.touch1_listing_body), the same opener the research-pack importer and the
    queue refill stage. Imported here and not at load, so a problem in that module never stops the sniper. None when the module or its text
    is unavailable, or when the text (with any state disclosure added) would fail the sender's copy rules or state gate: the caller then uses
    `opener_body`, the sniper's own copy, exactly as before. `cleared` is the target's attorney clearance (FL / KS), which the staged item
    carries too, so a cleared target is judged on its text and never loses the shared copy to a rule about the item."""
    try:
        fls = importlib.import_module("engine.free_lead_sourcing")
        body = fls.touch1_listing_body({"agent_name": agent_name, "street": street, "city": city, "state": state, "zip": zip_code,
                                        **({"property_class": "land"} if "LAND" in signals else {})})
    except Exception:                                           # noqa: BLE001 - any failure there means "use the sniper's own opener"
        return None
    if not isinstance(body, str) or not body.strip():
        return None
    body = na.ensure_state_disclosure(body, state, sg.LISTING_INQUIRY)
    probe = {"state": state, "zip": zip_code, "city": city, "body": body, **({"attorney_cleared": True} if cleared else {})}
    if na.copy_problems(na.clean_footer(body)) or na.state_block(probe):
        return None
    return body


def opener_body(first: str, street: str, city: str, signals: list[str], tail: str) -> str:
    """Two sentences and a question, no price: what the listing's own history says, who we are, and "is it still available". `tail` is the sign-off.
    The fallback copy: `candidate_item` uses it only when `shared_touch1` has no usable text."""
    land = "LAND" in signals
    what = "the lot" if land else "it"
    if "BOM" in signals:
        lead = f"Saw {street} is back on the market. I'm an investor and I'd like to look at {what} as-is."
    elif any(s.startswith("DROP") for s in signals):
        lead = f"Saw the price just came down on {street}. I'm an investor looking at {'lots' if land else 'fixers'} in {city}."
    else:
        lead = f"I'm an investor looking at {'lots' if land else 'fixers'} in {city} and noticed {street} has been listed a while."
    # v6.7: a live MLS listing already shows its photos online: ask what the photos don't show instead (engine/listing_media)
    ask = ("Is it still available, and is there anything the listing doesn't show about the condition, like the roof, furnace or foundation?"
           if not land else "Is it still available, and is there a survey, with water and sewer at the street?")
    return f"Hi {first},\n\n{lead} {ask}\n\n{tail}"


def sign_off(queue: list[dict[str, Any]]) -> str:
    """The sign-off the operator's real openers use (taken from an existing queue item), else built from the operator's settings."""
    for it in queue:
        m = re.search(r"\n[ \t]*\n(Thanks,\n.*)$", str(it.get("body") or ""), re.S)
        if m:
            return na.clean_footer(m.group(1)).rstrip()
    op = hc.operator()
    return f"Thanks,\n{op.get('first') or 'Maharsh'}\n\n{op.get('name')}, {op.get('postal')}\n{hc.OPT_OUT_LINE}"


def rank_boost(signals: list[str], row: dict[str, Any]) -> int:
    base = max([SIGNAL_BOOST.get(s, 0) for s in signals] or [0])      # "LAND" is a tag, not a signal
    return base + (10 if row.get("distress_keywords") else 0) + (5 if str(row.get("property_type") or "") in ("multi_family", "duplex_triplex") else 0)


def candidate_item(row: dict[str, Any], signals: list[str], agent: dict[str, str], tail: str, now: datetime) -> dict[str, Any]:
    state = str(row.get("state") or "").upper()
    street, city = str(row.get("address") or "").strip(), str(row.get("city") or "").strip()
    raw = strip_photos(row.get("raw") or {})
    body, copy = shared_touch1(agent["name"], street, city, state, str(row.get("zip") or ""), signals, cleared=row.get("attorney_cleared") is True), "touch1"
    if body is None:
        body, copy = opener_body(hc.first_name(agent["name"]) or "there", street, city, signals, tail), "sniper"
    body = na.ensure_state_disclosure(body, state, sg.LISTING_INQUIRY)
    slug = re.sub(r"[^a-z0-9]+", "-", f"{street}".lower()).strip("-")[:28]
    pruned = {"details": raw.get("details"), "tags": raw.get("tags"), "flags": raw.get("flags"), "description": {"text": row.get("description")}}
    item = {"id": f"SN-{now.astimezone(ET):%Y%m%d}-{state}-{row.get('zip')}-{slug}", "tier": "S", "state": state, "city": city, "zip": str(row.get("zip") or ""), "street": street,
            "address": f"{street}, {city}, {state} {row.get('zip')}", "ask": row.get("list_price"), "to": agent["email"], "agent_name": agent["name"], "subject": street, "status": "queued",
            "body": body, "boost": rank_boost(signals, row), "source": "listing_sniper",
            "sniper": {"signals": signals, "listing_id": listing_key(row), "agent_phone": agent["phone"], "office": agent["office"], "staged": na.utc_iso(now),
                       "metrics": row.get("_metrics") or {}, "property_type": str(row.get("property_type") or ""), "copy": copy},
            "audit": {"office": {"name": agent["office"], "email": agent["office_email"]}, "broker": {"name": agent["broker"]}, "raw": pruned}}
    if state in na.CENTRAL:
        item["timezone"] = "America/Chicago"
    return na.finish_item(item)


# -- the run ---------------------------------------------------------------------------------------------------------------------------------
@dataclass
class Report:
    pulled: int = 0
    flagged: int = 0
    staged: list[dict[str, Any]] = field(default_factory=list)
    refused: list[tuple[str, str]] = field(default_factory=list)          # (street, why) for flagged listings that failed a gate
    calls: list[dict[str, str]] = field(default_factory=list)             # flagged, no usable e-mail but a phone: call these
    skipped_targets: list[tuple[str, str]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    out_of_area: int = 0                                                  # listings dropped because they are in another state / outside the target's ZIPs


def screen(row: dict[str, Any], cfg: dict[str, Any]) -> str | None:
    """Why a listing is not worth an opener (None = fine): price band, property type, a for-sale status, and move-in-ready retail with no distress words."""
    price = row.get("list_price")
    land = str(row.get("property_type") or "") == "land"
    lo, hi = (cfg.get("land_ask_min", 15000), cfg.get("land_ask_max", 55000)) if land else (cfg["ask_min"], cfg["ask_max"])
    if not price or price < lo or price > hi:
        return "outside the price band"
    if cfg["property_types"] and str(row.get("property_type") or "") not in cfg["property_types"]:
        return f"property type {row.get('property_type')}"
    if str(row.get("status") or "").lower() in ("pending", "contingent", "sold"):
        return "not for sale right now"
    if RETAIL.search(str(row.get("description") or "")) and not row.get("distress_keywords"):
        return "move-in-ready retail, no distress words"
    return None


def target_blocked(state: str, cleared: bool = False) -> str | None:
    """A target whose state could not be sent to at all is not pulled. A target the operator marked `attorney_cleared: true` (after a licensed attorney in that
    state agreed in writing: Florida and Kansas need it) passes the clearance rule; every other state rule still applies."""
    lines = "\n".join(sg.disclosure_lines(state, na.state_rules()))
    return sg.blocked_reason(state, sg.LISTING_INQUIRY, lines, na.state_rules(), item_cleared=cleared)


def run(cfg: dict[str, Any], fetch: Callable[[str], list[dict[str, Any]]], now: datetime, st: dict[str, Any], seen: dict[str, dict[str, Any]], queue: list[dict[str, Any]],
        ctx_live: Any, ctx_cheap: Any, *, deadline: datetime | None = None) -> Report:
    rep = Report()
    flagged: list[tuple[dict[str, Any], list[str]]] = []
    for t in cfg.get("targets") or []:
        tcleared = t.get("attorney_cleared") is True
        why = target_blocked(str(t.get("state") or ""), tcleared)
        if why:
            rep.skipped_targets.append((str(t.get("label") or t.get("location")), why))
            continue
        if deadline and datetime.now(timezone.utc) > deadline:
            rep.errors.append(f"stopped before {t.get('label')}: time limit")
            break
        try:
            rows = fetch(str(t["location"]))
        except Exception as exc:                                # noqa: BLE001 - one market failing never stops the others; a refusal is recorded, never retried
            rep.errors.append(f"{t.get('label')}: {type(exc).__name__}")
            if type(exc).__name__ == "ProviderBlocked":
                break
            continue
        tstate = str(t.get("state") or "").upper()
        tcfg = {**cfg, **{k: t[k] for k in ("ask_min", "ask_max", "property_types", "land_ask_min", "land_ask_max") if k in t}}
        zips = {str(z) for z in (t.get("zips") or [])}
        keep = [r for r in rows if str(r.get("state") or "").upper() == tstate and (not zips or str(r.get("zip") or "") in zips)]
        rep.out_of_area += len(rows) - len(keep)                         # a Kansas City, KS search also returns Kansas City, MO homes: they are dropped here, never staged
        bench = zip_benchmarks(keep)
        for row in keep:
            rep.pulled += 1
            row = {**row, "raw": strip_photos(row.get("raw") or {}), "attorney_cleared": tcleared}
            prev = seen.get(listing_key(row))
            signals = classify(row, prev, now, tcfg, bench)
            update_seen(seen, row, now)
            if signals and not screen(row, tcfg):
                row = {**row, "_metrics": metrics(row, bench)}
                flagged.append((row, signals + (["LAND"] if str(row.get("property_type") or "") == "land" else [])))
    flagged.sort(key=lambda x: -rank_boost(x[1], x[0]))
    rep.flagged = len(flagged)
    tail = sign_off(queue)
    noon = now.astimezone(ET).replace(hour=14, minute=0, second=0, microsecond=0)
    seen_streets = {it.get("street_key") for it in queue} | {na.normalize_street(r.get("street")) for r in st.get("sends") or []}
    for row, signals in flagged:
        if len(rep.staged) >= int(cfg["max_candidates"]):
            break
        agent = agent_of(row)
        street = str(row.get("address") or "")
        if na.normalize_street(street) in seen_streets or (seen.get(listing_key(row)) or {}).get("staged"):
            continue
        if not agent["email"]:
            if agent["phone"]:
                rep.calls.append({"street": f"{street}, {row.get('city')}, {row.get('state')}", "agent": agent["name"], "phone": agent["phone"], "signals": "+".join(signals),
                                  "zip": str(row.get("zip") or ""), "office": agent["office"], "metrics": row.get("_metrics") or {}})
            else:
                rep.refused.append((street, "no agent e-mail or phone on the listing"))
            continue
        item = candidate_item(row, signals, agent, tail, now)
        if row.get("attorney_cleared") is True:
            item["attorney_cleared"] = True                       # only a target the operator marked cleared; the gate still applies every other rule
        live = len(rep.staged) < int(cfg["verify_top"])
        why = na.refusal(item, ctx_live if live else ctx_cheap, noon)
        problems = na.copy_problems(na.clean_footer(item["body"]))
        if why and why[0] == "permanent":
            rep.refused.append((street, why[1][:150]))
            if agent["phone"] and not str(why[1]).startswith("pre-send gate [reo]") and "do-not-contact" not in str(why[1]):
                # a bank-owned (REO) house is not called (not a wholesale seller) and neither is an agent who asked us to stop (the stop covers the person, not only the address)
                rep.calls.append({"street": f"{street}, {row.get('city')}, {row.get('state')}", "agent": agent["name"], "phone": agent["phone"], "signals": "+".join(signals) + " (e-mail refused)",
                                  "zip": str(row.get("zip") or ""), "office": agent["office"], "metrics": row.get("_metrics") or {}})
            continue
        if problems:
            rep.refused.append((street, "copy: " + "; ".join(problems[:2])))
            continue
        item["sniper"]["verified_live"] = live
        rep.staged.append(item)
        seen_streets.add(item["street_key"])
        (seen.setdefault(listing_key(row), {}))["staged"] = na.utc_iso(now)
    return rep


# -- staging and release ----------------------------------------------------------------------------------------------------------------------
def stage_into_queue(items: list[dict[str, Any]], *, hold: bool = True, queue_path: Path | None = None) -> int:
    """Append the items to the sender's queue file (never twice: by id, address or street) and, unless `hold` is False, add their ids to its hold list.
    Read-modify-write in one short step, atomic; the sender picks the file up on its next tick."""
    path = queue_path or na.QUEUE_PATH
    with na.file_lock("queue"):                                 # the same lock `--hold` / `--release` take: neither can lose the other's change
        q = na.read_json(path, {}) or {}
        have_ids = {i.get("id") for i in q.get("items") or []}
        have_to = {i.get("to") for i in q.get("items") or []}
        have_st = {na.normalize_street(i.get("street")) for i in q.get("items") or []}
        added = [it for it in items if it["id"] not in have_ids and it["to"] not in have_to and it["street_key"] not in have_st]
        q["items"] = list(q.get("items") or []) + added
        if hold:
            q["hold"] = list(dict.fromkeys(list(q.get("hold") or []) + [it["id"] for it in added]))
        na.atomic_write_json(path, q)
    return len(added)


def release_staged(day: str, limit: int | None, queue_path: Path | None = None) -> list[str]:
    """Take today's staged sniper items off the hold list, best first (their boost), up to `limit`. The sender re-checks every gate at send time."""
    path = queue_path or na.QUEUE_PATH
    with na.file_lock("queue"):
        q = na.read_json(path, {}) or {}
        held = set(q.get("hold") or [])
        cand = sorted([i for i in q.get("items") or [] if str(i.get("id", "")).startswith(f"SN-{day}-") and i.get("id") in held], key=lambda i: -(i.get("boost") or 0))
        pick = [i["id"] for i in (cand[:limit] if limit else cand)]
        q["hold"] = [h for h in q.get("hold") or [] if h not in pick]
        na.atomic_write_json(path, q)
    return pick


# -- the clean release (2026-11-28) -----------------------------------------------------------------------------------------------------------
RELEASE_RATIO_MAX = 0.70                                    # ask $/sq ft vs the same-ZIP median of the pull: the operator's hand rule of 2026-11-27
STALE_MAX_ASK = 100_000                                     # a STALE signal alone qualifies only under this ask
DEFAULT_RELEASE_LIMIT = na.MAX_AUTO_RELEASE                 # 15 openers a day (operator 2026-11-29); a hand-run --limit may ask for more
RELEASE_DAYS = na.SNIPER_RELEASE_DAYS                       # Tuesday-Saturday: Monday's list is the operator's own timer, Sunday is closed to cold mail
EXCLUDE_PATH = SNIPER_DIR / "release_exclusions.json"       # git-ignored DATA, never code: {"streets": ["<street key>"...], "agents": ["<e-mail>" | "@domain" ...]}
KILLED_RECORDS = {"demo_kill", "dead_retail", "no_deal", "under_contract", "off_market"}
BAD_MLS = re.compile(r"contract|contingen|pending|kick|hold|option|backup|back[_ -]?up|offer|sold|closed|withdraw|cancel|expire|off[_ -]?market|temp|coming|delay", re.I)
# A tenant-occupied house is not a clean opener: tenants, Section 8, a lease, month-to-month, a non-owner "occupied", squatters, no showings / no access / do not disturb. An
# OWNER-occupied house IS allowed (operator 2026-11-29; the reply engine asks the seller's preferred move-out timing), and so are owner-occupant marketing copy and
# "unoccupied" / "not occupied". The structured field "Occupant Type" counts when it says Tenant / squatter / partial.
_OCC_NEUTRAL = re.compile(r"(?i)\b(?:owner|seller|homeowner)[- /]?occup\w*|\boccupied\s+by\s+(?:the\s+)?(?:owner|seller|homeowner)\b|\bun-?occupied\b|\bnot\s+(?:currently\s+)?occupied\b|\bnon[- ]?occupied\b|\bvacant\s+and\s+unoccupied\b")
_OCC_WORDS = re.compile(r"(?i)\btenants?\b|\boccupied\b|\bsection\s*8\b|\bhousing\s+choice\b|\bleases?\b|\bleased\b|\bmonth[- ]to[- ]month\b|\brented\b|\bsquatters?\b|"
                        r"\bno\s+showings?\b|\bshowings?\s+(?:are\s+)?(?:not\s+allowed|on\s+hold|suspended)\b|\bdo\s+not\s+disturb\b|\bno\s+(?:interior\s+)?access\b")
_OCC_KEYS = re.compile(r"(?i)possession|showing|occupan|access|tenant|lease")
STRONG_SIGNALS = ("BOM", "DROP10", "DROP15", "DROP20")
_NOT_A_WHOLESALE_SELLER = re.compile(
    r"(?i)land[- ]?bank|government[- ]?owned|(?:city|county|state|municipal|municipality)[- ]owned|\bhud\b|\bfannie mae\b|\bfreddie mac\b|\bhomepath\b|\bhomesteps\b|"
    r"bank[- ]?owned|lender[- ]?owned|real\s*estate\s*owned|\breo\b|short[- ]?sale|\bforeclos|\bauction\b|"
    r"\b(?:50\s?%|fifty percent|one[- ]half|1/2|half)\s+(?:undivided\s+)?(?:interest|share|ownership)|\bundivided\s+(?:50|fifty|one[- ]half|1/2)|"
    r"tenants?[- ]in[- ]common|\bcondo(?:minium)?s?\b")
_NEGATED = re.compile(r"(?i)short\s*sale\s*[-:]?\s*(?:no|standard|none|n/?a|not\s+applicable|false)\b|not\s+a\s+short\s*sale|no\s+short\s*sale|not\s+(?:a\s+)?(?:bank|lender)[- ]owned|no\s+hud")
# "Short Sale: Standard" (a Cleveland / Indianapolis MLS field) means an ordinary sale: 34 of 36 "ownership" holds on 2026-11-29's Ohio pass were this one phrase. "Short Sale: ThirdPartyApproval" / "Yes" still match.


def _item_text(item: dict[str, Any]) -> str:
    raw = (item.get("audit") or {}).get("raw") or {}
    bits = [str(((raw.get("description") or {}).get("text")) or ""), str(item.get("agent_name") or ""), str((item.get("sniper") or {}).get("office") or ""),
            " ".join(str(t) for t in raw.get("tags") or []), str((item.get("sniper") or {}).get("property_type") or "")]
    bits += [str(t) for d in raw.get("details") or [] for t in (d.get("text") or [])]
    return _NEGATED.sub(" ", " | ".join(bits))


def ownership_problem(item: dict[str, Any]) -> str | None:
    """Why this is not a house we can buy from an ordinary seller: Land Bank / government / lender-owned / bank-owned / short sale / a partial interest / a condo."""
    from engine import presend_gate as pg
    m = _NOT_A_WHOLESALE_SELLER.search(_item_text(item))
    if m:
        return f"'{m.group(0).strip()[:30]}' in the listing"
    raw = (item.get("audit") or {}).get("raw") or {}
    reo = pg.reo_reasons(raw)
    return f"REO / short-sale evidence: {reo[0][:50]}" if reo else None


def release_exclusions(path: Path | None = None) -> dict[str, list[str]]:
    data = na.read_json(path or EXCLUDE_PATH, {}) or {}
    return {"streets": [str(x).lower() for x in data.get("streets") or []], "agents": [str(x).lower() for x in data.get("agents") or []]}


def exclusion_problem(item: dict[str, Any], ex: dict[str, list[str]]) -> str | None:
    """An agent or street the operator keeps out of every automatic release (from the git-ignored exclusions file)."""
    key = str(item.get("street_key") or na.normalize_street(item.get("street")) or "").lower()
    to = str(item.get("to") or "").lower()
    if key and any(x and x in key for x in ex["streets"]):
        return "street on the operator's exclusion list"
    if to and any(x and (to == x or (x.startswith("@") and to.endswith(x))) for x in ex["agents"]):
        return "agent on the operator's exclusion list"
    return None


# Cleveland-area suburbs with a municipal point-of-sale (POS) inspection / certificate requirement, which an as-is investor purchase cannot skip (operator 2026-11-29: "block
# automated release"). THE LIST IS THE OPERATOR'S, UNVERIFIED: it was not checked against each city's ordinance, and it is exact-match on the listing's city (so "Bedford Heights",
# "Warrensville Heights" and "Cleveland" itself are NOT covered; Cleveland proper and Franklin County / Columbus stay open). East Cleveland is also matched by its ZIP, 44112.
OH_POS_SUBURB_BLOCK: dict[str, tuple[str, ...]] = {
    "cities": ("east cleveland", "cleveland heights", "shaker heights", "euclid", "garfield heights", "maple heights", "bedford", "university heights", "south euclid"),
    "zips": ("44112",),
}
POS_REASON = "oh_pos_suburb"


def oh_pos_suburb_problem(item: dict[str, Any]) -> str | None:
    """An Ohio house in a point-of-sale-inspection suburb (`OH_POS_SUBURB_BLOCK`): never auto-released. Matches the item's city exactly (case and punctuation ignored) or its ZIP."""
    if str(item.get("state") or "").upper() != "OH":
        return None
    city = re.sub(r"[^a-z ]", "", str(item.get("city") or "").lower()).strip()
    city = re.sub(r"\s+", " ", city)
    zip5 = re.sub(r"\D", "", str(item.get("zip") or ""))[:5]
    if city in OH_POS_SUBURB_BLOCK["cities"]:
        return f"{str(item.get('city')).strip()}, OH is a point-of-sale inspection suburb on the operator's block list"
    if zip5 in OH_POS_SUBURB_BLOCK["zips"]:
        return f"ZIP {zip5} (East Cleveland) is on the operator's point-of-sale block list"
    return None


MULTI_TYPES = ("multi_family", "duplex_triplex")
_MULTI_WORDS = re.compile(r"(?i)\b(?:duplex|triplex|fourplex|quadplex|quad-?plex|(?:2|two|3|three|4|four)[- ]?(?:family|unit|flat)s?|multi[- ]?family)\b")
MIN_BUYER_MAX = 15_000                                      # an underwritten deal whose buyer maximum is under this is unworkable ...
MIN_BUYER_MAX_SHARE = 0.55                                  # ... and so is one whose buyer maximum is under this share of the ask (operator 2026-11-29)


def multi_unit_problem(item: dict[str, Any]) -> str | None:
    """A Michigan 2-4 unit house is never auto-released: the Detroit duplex comps run about 27.5% high and the rent roll decides the number."""
    if str(item.get("state") or "").upper() != "MI":
        return None
    raw = (item.get("audit") or {}).get("raw") or {}
    desc = str(((raw.get("description") or {}).get("text")) or "")
    ptype = str((item.get("sniper") or {}).get("property_type") or ((raw.get("description") or {}).get("type")) or "")
    if item.get("unit_branch") == "multi" or ptype in MULTI_TYPES:
        return f"2-4 unit house ({item.get('unit_branch') or ptype})"
    if re.search(r"(?i)\b2-4 unit house\b", str(item.get("uw_notes") or "")):                  # the underwriter read the ASSESSOR's use code: a duplex listed as "single family", priced with no comps (needs_comps, no unit_branch)
        return "2-4 unit house (the underwriter's note)"
    m = _MULTI_WORDS.search(desc)
    return f"'{m.group(0)}' in the listing" if m else None


def underwater_problem(item: dict[str, Any]) -> str | None:
    """An underwritten deal that cannot work: the buyer maximum is under $15,000 or under 55% of the ask. Not underwritten (no buyer maximum on record) = no verdict, so it passes;
    an unverified ARV alone is NOT a reason (a real gem can read 2.5x its ask)."""
    bm, ask = item.get("buyer_max"), item.get("ask") or ((item.get("sniper") or {}).get("metrics") or {}).get("ask")
    if bm is None or not isinstance(bm, (int, float)):
        return None
    if bm < MIN_BUYER_MAX:
        return f"buyer maximum ${bm:,.0f} is under ${MIN_BUYER_MAX:,}"
    if ask and bm < MIN_BUYER_MAX_SHARE * float(ask):
        return f"buyer maximum ${bm:,.0f} is under {MIN_BUYER_MAX_SHARE:.0%} of the ${float(ask):,.0f} ask"
    return None


def record_problem(item: dict[str, Any]) -> str | None:
    """A killed underwriting record (dead_retail, demo_kill, no_deal ...), an operator mark, or the operator's own MLS check that says REO (`reo_manual_dc`): never auto-released."""
    if item.get("reo_manual_dc"):
        return "reo_manual_dc: the operator's MLS check shows REO / bank-owned (a manual double-close deal, never auto-released)"
    if item.get("record_state") in KILLED_RECORDS:
        return f"underwriting record is {item['record_state']}"
    if item.get("operator_state"):
        return f"operator mark: {item['operator_state']}"
    return None


def status_problem(item: dict[str, Any]) -> str | None:
    """The stored listing says pending / contingent / under contract / coming soon / a hold (its flags, status and MLS status wording)."""
    raw = (item.get("audit") or {}).get("raw") or {}
    flags = raw.get("flags") or {}
    if flags.get("is_pending") or flags.get("is_contingent"):
        return "listing flags say pending / contingent"
    for k in ("status", "mls_status"):
        v = str(raw.get(k) or "")
        if v and BAD_MLS.search(v):
            return f"listing {k} reads \"{v}\""
    return None


def occupancy_problem(item: dict[str, Any]) -> str | None:
    """Tenant / occupied / Section 8 / lease / no-showing evidence in the listing's occupancy fields or remarks (not a vacant house we can walk)."""
    raw = (item.get("audit") or {}).get("raw") or {}
    texts = [str(((raw.get("description") or {}).get("text")) or "")]
    for d in raw.get("details") or []:
        for t in d.get("text") or []:
            k, _, v = str(t).partition(":")
            if re.search(r"(?i)occupant\s*type", k):
                if re.search(r"(?i)tenant|squatter|partial", v):                  # Occupant Type: Owner is allowed (operator 2026-11-29); the reply engine asks about move-out timing
                    return f"Occupant Type: {v.strip()[:20]}"
            elif _OCC_KEYS.search(k):
                texts.append(v)
    m = _OCC_WORDS.search(_OCC_NEUTRAL.sub(" ", " | ".join(texts)))
    return f"'{m.group(0).strip()[:30]}' in the listing" if m else None


def strength_problem(item: dict[str, Any]) -> tuple[str, str] | None:
    """(code, why) when the numbers are not strong enough, else None: a BOM, a 10%+ drop or a STALE listing under $100,000, AND ask $/sq ft at or under 0.70 of its ZIP."""
    sn = item.get("sniper") or {}
    sig = set(sn.get("signals") or [])
    m = sn.get("metrics") or {}
    ask = m.get("ask") or item.get("ask")
    if not (sig & set(STRONG_SIGNALS)) and not ("STALE" in sig and ask and float(ask) < STALE_MAX_ASK):
        return "signal", f"no qualifying signal ({'+'.join(sorted(sig)) or 'none'}; STALE needs an ask under ${STALE_MAX_ASK:,})"
    ratio = m.get("ratio")
    if ratio is None:
        return "ratio", "no $/sq ft ratio on record (living area or ZIP benchmark missing)"
    if float(ratio) > RELEASE_RATIO_MAX:
        return "ratio", f"ratio {ratio} is above {RELEASE_RATIO_MAX}"
    return None


def _signal_rank(item: dict[str, Any]) -> int:
    sig = (item.get("sniper") or {}).get("signals") or []
    return 0 if "BOM" in sig else 1 if any(x.startswith("DROP") for x in sig) else 2


def release_capacity(st: dict[str, Any], queue: list[dict[str, Any]], ctx: Any, now: datetime) -> dict[str, int]:
    """How many MORE openers may be released today: the mailboxes' remaining rolling-24-hour slots (account_cap less what each already sent; a paused mailbox
    has none) minus the openers already released and still waiting (`live_count` on the sender's own queue)."""
    slots = 0
    for a in na.load_accounts():
        if na.pause_active(st, now, a.id):
            continue
        slots += max(0, na.account_cap(a, st, now) - na.sent_in_last(st, now, account=a.id))
    backlog = na.live_count([i for i in queue if not i.get("held")], ctx, now)
    return {"slots": slots, "backlog": backlog, "room": max(0, slots - backlog)}


def release_ids(ids: list[str], queue_path: Path | None = None) -> None:
    """Take exactly these ids off the hold list, under the same queue lock `--hold` / `--release` take."""
    path = queue_path or na.QUEUE_PATH
    with na.file_lock("queue"):
        q = na.read_json(path, {}) or {}
        q["hold"] = [h for h in q.get("hold") or [] if h not in set(ids)]
        na.atomic_write_json(path, q)


def auto_release_clean(day: str, *, limit: int = DEFAULT_RELEASE_LIMIT, now: datetime, st: dict[str, Any], ctx: Any, queue_path: Path | None = None,
                       extra: list[dict[str, Any]] | None = None, dry_run: bool = False, weekdays_only: bool = True,
                       exclusions: dict[str, list[str]] | None = None) -> dict[str, Any]:
    """Release ONLY the clean, strong openers staged on `day`, best first, never more than `limit` and never more than the mailboxes can send.

    Clean = every rule: not NJ, not hand-only, not on a dead / sold / under-contract thread, not Land Bank / government / lender-owned / bank-owned / short sale /
    partial interest / condo, not tenant-occupied / Section 8 / leased / no-showing (owner-occupied is allowed), not pending, not an Ohio point-of-sale-inspection suburb (`OH_POS_SUBURB_BLOCK`), not a Michigan 2-4 unit, not an underwritten deal whose buyer maximum is under $15,000 or 55% of the ask, not a killed underwriting record (dead_retail, demo_kill ...) or an operator `reo_manual_dc` flag, not on the
    operator's exclusion list, a BOM or a 10%+ drop or a STALE under $100,000 AND ask $/sq ft <= 0.70 of the same-ZIP median, one opener per recipient, and the sender's own
    full pre-send gate (`refusal`: live MX, current brokerage, REO, role / AOL / retired / bounced / do-not-contact, already written to from any mailbox, the state gate
    with its attorney-clearance flag) says go. Everything else stays held, with the reason. `extra` = items staged in memory (a dry run); `dry_run` writes nothing.
    Tuesday-Saturday only (`weekdays_only`, `RELEASE_DAYS`): Monday's list is the operator's own timer; at most 15 a day from the daemon."""
    n = now.astimezone(ET)
    out: dict[str, Any] = {"day": day, "limit": limit, "dry_run": dry_run, "released": [], "stayed": [], "counts": {}, "capacity": {}, "skipped": None}
    if weekdays_only and n.weekday() not in RELEASE_DAYS:
        out["skipped"] = "openers are released Tuesday-Saturday only (Monday's list is the operator's own release; Sunday is closed to cold mail)"
        return out
    ex = exclusions if exclusions is not None else release_exclusions()
    queue = na.load_queue(queue_path=queue_path or na.QUEUE_PATH) if (queue_path or na.QUEUE_PATH).exists() else []
    cands = [i for i in queue if str(i.get("id", "")).startswith(f"SN-{day}-") and i.get("held")]
    have = {i["id"] for i in cands}
    cands += [{**i, "held": True} for i in (extra or []) if i["id"] not in have and str(i.get("id", "")).startswith(f"SN-{day}-")]
    book = na.load_thread_status()
    stay: list[tuple[dict[str, Any], str, str]] = []
    ok: list[dict[str, Any]] = []
    for it in cands:
        state = str(it.get("state") or "").upper()
        ts = na.thread_status_of(it.get("street_key") or na.normalize_street(it.get("street")), book)
        if state in na.NEVER_NJ:
            stay.append((it, "nj", "New Jersey is never released"))
        elif it.get("hand_only"):
            stay.append((it, "hand_only", f"hand-only: {str(it['hand_only'])[:60]}"))
        elif ts and ts.get("status") in ("under_contract", "sold", "dead"):
            stay.append((it, "thread", f"thread marked {ts['status']}"))
        elif (why := record_problem(it)):
            stay.append((it, "record", why))
        elif (why := status_problem(it)):
            stay.append((it, "status", why))
        elif (why := ownership_problem(it)):
            stay.append((it, "ownership", why))
        elif (why := oh_pos_suburb_problem(it)):
            stay.append((it, POS_REASON, why))
        elif (why := multi_unit_problem(it)):
            stay.append((it, "multi_unit", why))
        elif (why := underwater_problem(it)):
            stay.append((it, "underwater", why))
        elif (why := occupancy_problem(it)):
            stay.append((it, "occupied", why))
        elif (why := exclusion_problem(it, ex)):
            stay.append((it, "excluded", why))
        elif (bad := strength_problem(it)):
            stay.append((it, bad[0], bad[1]))
        else:
            ok.append(it)
    ok.sort(key=lambda i: (float(((i.get("sniper") or {}).get("metrics") or {}).get("ratio")), _signal_rank(i), -(i.get("boost") or 0), str(i.get("id"))))
    cap = release_capacity(st, queue, ctx, now)
    quota = min(int(limit), cap["room"])
    noon = n.replace(hour=14, minute=0, second=0, microsecond=0)               # staging's own trick: a timing hold (Texas 9:30) is the sender's to enforce, not a reason to stay held
    pick: list[dict[str, Any]] = []
    to_seen: set[str] = set()
    for it in ok:
        if len(pick) >= quota:
            stay.append((it, "over_capacity" if cap["room"] <= int(limit) else "over_limit",
                         f"the day's room is used (limit {limit}, capacity room {cap['room']})"))
            continue
        if it.get("to") in to_seen:
            stay.append((it, "duplicate_recipient", "one opener per recipient address"))
            continue
        why = na.refusal({**it, "held": False}, ctx, noon)
        if why:
            stay.append((it, f"gate_{why[0]}", why[1][:110]))
            continue
        pick.append(it)
        to_seen.add(it.get("to"))
    if pick and not dry_run:
        release_ids([i["id"] for i in pick], queue_path)
        after = {i["id"]: i for i in na.load_queue(queue_path=queue_path or na.QUEUE_PATH)}
        still = [i for i in pick if (after.get(i["id"]) or {}).get("held")]
        for i in still:                                                         # another hold entry (a street / address needle) still covers it: not released
            stay.append((i, "still_held", "another hold entry still covers it"))
        pick = [i for i in pick if i not in still]
    out["released"] = [{"id": i["id"], "street": i.get("street"), "signals": "+".join((i.get("sniper") or {}).get("signals") or []),
                        "ratio": ((i.get("sniper") or {}).get("metrics") or {}).get("ratio"), "ask": ((i.get("sniper") or {}).get("metrics") or {}).get("ask") or i.get("ask")} for i in pick]
    out["stayed"] = [{"id": i["id"], "street": i.get("street"), "code": code, "why": why} for i, code, why in stay]
    for _i, code, _w in stay:
        out["counts"][code] = out["counts"].get(code, 0) + 1
    out["capacity"] = cap
    return out


def print_release(res: dict[str, Any]) -> None:
    tag = " (DRY RUN, nothing written)" if res["dry_run"] else ""
    if res.get("skipped"):
        print(f"clean release{tag}: {res['skipped']}")
        return
    cap = res["capacity"]
    print(f"clean release{tag}: {len(res['released'])} released of {len(res['released']) + len(res['stayed'])} held candidates "
          f"(limit {res['limit']}; mailbox slots left {cap.get('slots')}, already released and waiting {cap.get('backlog')}, room {cap.get('room')})")
    if res["released"]:
        print("\nReleased:\n  id | street | signal | ratio | ask")
        for r in res["released"]:
            print(f"  {r['id']} | {r['street']} | {r['signals']} | {r['ratio']} | {('$' + format(r['ask'], ',.0f')) if r.get('ask') else '-'}")
    if res["counts"]:
        print("\nStayed held, by reason: " + ", ".join(f"{k} {v}" for k, v in sorted(res["counts"].items(), key=lambda kv: -kv[1])))
        for s in res["stayed"][:15]:
            print(f"  {s['id']} | {s['street']} | {s['code']}: {s['why']}")
        if len(res["stayed"]) > 15:
            print(f"  ... and {len(res['stayed']) - 15} more")


def write_report(rep: Report, now: datetime, cfg: dict[str, Any], *, out_dir: Path | None = None) -> Path:
    out_dir = out_dir or na.DROPS
    day = now.astimezone(ET).strftime("%Y%m%d")
    lines = [f"# Back-on-market / price-drop sniper, {now.astimezone(ET):%A %b %-d %-I:%M %p} ET", "",
             f"Pulled {rep.pulled} listings; {rep.flagged} flagged (BOM or a {cfg['price_drop_pct']}%+ drop inside {cfg['price_drop_hours']} h); {len(rep.staged)} staged HELD; "
             f"{len(rep.refused)} refused by a gate; {len(rep.calls)} to call; {rep.out_of_area} dropped as outside the target state / ZIPs. Nothing was sent.", "",
             "Release: `.venv/bin/python scripts/bom_price_drop_sniper.py --release-staged today --limit 20`", ""]
    if rep.skipped_targets:
        lines += ["## Markets not pulled (state gate)"] + [f"- {a}: {b}" for a, b in rep.skipped_targets] + [""]
    if rep.errors:
        lines += ["## Errors"] + [f"- {e}" for e in rep.errors] + [""]
    lines += ["## Staged openers (held, best first)", "", "| # | Street | Signal | Agent | Brokerage | Live-checked | Phone |", "|---:|---|---|---|---|---|---|"]
    for n, it in enumerate(rep.staged, 1):
        s = it["sniper"]
        lines.append(f"| {n} | {it['address']} | {'+'.join(s['signals'])} | {it['agent_name']} | {s['office']} | {'yes' if s.get('verified_live') else 'offline only'} | {s['agent_phone']} |")
    lines += ["", "## Top 15 with the numbers (ask, days on market, cut from the stated original price, ask $/sq ft vs the same-ZIP median of this pull)", "",
              "| # | Street | ZIP | Signal | Ask | DOM | Cut | $/sf | ZIP median $/sf | Ratio |", "|---:|---|---|---|---:|---:|---:|---:|---:|---:|"]
    for n, it in enumerate(rep.staged[:15], 1):
        m = (it["sniper"].get("metrics") or {})
        lines.append(f"| {n} | {it['street']} | {it['zip']} | {'+'.join(it['sniper']['signals'])} | {'$' + format(m['ask'], ',.0f') if m.get('ask') else '-'} | {m.get('dom') if m.get('dom') is not None else '-'} | "
                     f"{str(m['cut_pct']) + '%' if m.get('cut_pct') is not None else '-'} | {m.get('ppsf') or '-'} | {m.get('zip_median_ppsf') or '-'} | {m.get('ratio') or '-'} |")
    if rep.calls:
        lines += ["", "## Call these (no e-mail we may use; bank-owned houses left out)", "",
                  "| # | Street | ZIP | Signal | Ask | DOM | Cut | Ratio | Agent | Brokerage | Published phone |", "|---:|---|---|---|---:|---:|---:|---:|---|---|---|"]
        for n, c in enumerate(rep.calls, 1):
            m = c.get("metrics") or {}
            lines.append(f"| {n} | {c['street']} | {c.get('zip', '')} | {c['signals']} | {'$' + format(m['ask'], ',.0f') if m.get('ask') else '-'} | {m.get('dom') if m.get('dom') is not None else '-'} | "
                         f"{str(m['cut_pct']) + '%' if m.get('cut_pct') is not None else '-'} | {m.get('ratio') or '-'} | {c['agent']} | {c.get('office', '')} | {c['phone']} |")
    if rep.refused:
        lines += ["", "## Refused by a gate"] + [f"- {a}: {b}" for a, b in rep.refused[:60]]
    path = out_dir / f"sniper_{day}.md"
    na.atomic_write_json_text(path, "\n".join(lines) + "\n")
    return path


def live_fetch() -> Callable[[str], list[dict[str, Any]]]:
    """The provider call (Realtor.com via homeharvest), after robots.txt allowed it and while the provider's own refusal pause is off."""
    from engine import homeharvest_provider as hh
    held = hh.blocked()
    if held:
        raise RuntimeError(f"the listing provider is paused after a refusal: {held}")
    return lambda location: hh.active_listings(location)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pull", action="store_true", help="pull live listings (robots.txt checked first)")
    ap.add_argument("--from-file", metavar="FILE", help="a JSON list of normalized listings instead of a live pull")
    ap.add_argument("--targets", metavar="FILE", help="a different targets file (default config/sniper_targets.yaml)")
    ap.add_argument("--stage-queue", action="store_true", help="add the verified openers to the sender's queue, HELD")
    ap.add_argument("--auto-release", type=int, default=0, metavar="N", help="with --stage-queue: release the best N right away (still re-checked at send time)")
    ap.add_argument("--auto-release-clean", nargs="?", const="run", choices=("run", "on", "off", "status"), metavar="[on|off|status]",
                    help="no value: after staging (or on today's held openers) release ONLY the clean, strong ones, at most --limit (default 25) and never more than the mailboxes can send; "
                         "on / off / status: let the daemon pass it on weekdays (default off)")
    ap.add_argument("--release-weekends", action="store_true", help="let --auto-release-clean run on a Sunday or Monday too (the daemon runs it Tuesday-Saturday only)")
    ap.add_argument("--release-staged", nargs="?", const="today", metavar="DAY", help="release staged openers of DAY (today or YYYYMMDD)")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--daily", choices=("on", "off"), help="let the daemon start the sniper once a day after 6:30 AM ET")
    ap.add_argument("--dry-run", action="store_true", help="flag and report; remember nothing, stage nothing")
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args(argv)
    now = datetime.now(timezone.utc)
    if a.daily:
        ctl = na.sniper_settings()
        ctl["daily"] = a.daily == "on"
        if a.auto_release:
            ctl["auto_release"] = a.auto_release
        na.atomic_write_json(na.SNIPER_CONTROL_PATH, ctl)
        print(f"daily sniper: {a.daily}" + (f" (auto-release {ctl.get('auto_release', 0)})" if ctl.get("auto_release") else ""))
        return 0
    if a.auto_release_clean in ("on", "off", "status"):
        ctl = na.sniper_settings()
        if a.auto_release_clean != "status":
            ctl["auto_release_clean"] = a.auto_release_clean == "on"
            if a.auto_release_clean == "on" and a.limit:
                ctl["auto_release_limit"] = int(a.limit)
            na.atomic_write_json(na.SNIPER_CONTROL_PATH, ctl)
        print(f"auto-release-clean: {'on' if ctl.get('auto_release_clean') is True else 'off'} (limit {int(ctl.get('auto_release_limit') or DEFAULT_RELEASE_LIMIT)}; weekdays only; "
              f"daily sniper {'on' if ctl.get('daily') else 'off'})")
        return 0
    clean = a.auto_release_clean == "run"
    if clean and a.auto_release:
        print("use either --auto-release N (releases the best N unconditionally) or --auto-release-clean (releases only the clean, strong ones), not both")
        return 2
    release_limit = int(a.limit) if a.limit is not None else DEFAULT_RELEASE_LIMIT
    if a.release_staged:
        day = now.astimezone(ET).strftime("%Y%m%d") if a.release_staged == "today" else a.release_staged
        picked = release_staged(day, a.limit)
        print(f"released {len(picked)} staged opener(s) of {day}: " + ", ".join(picked[:8]) + (" ..." if len(picked) > 8 else ""))
        return 0
    if (a.status or not (a.pull or a.from_file)) and not clean:
        print(json.dumps(na.read_json(LAST_RUN_PATH, {"last_run": None}), indent=1))
        return 0
    cfg = load_config(Path(a.targets) if a.targets else None)
    if not (a.pull or a.from_file):                          # --auto-release-clean on its own: today's held openers
        return _clean_only(now, release_limit, a.dry_run, a.release_weekends)
    if a.from_file:
        rows = json.loads(Path(a.from_file).read_text(encoding="utf-8"))
        fetch = lambda location: [r for r in rows if (r.get("_target") in (None, location))]          # noqa: E731
    else:
        try:
            if not robots_allows(fetch_robots()):
                print(f"robots.txt does not allow {SEARCH_PATH} for us (or could not be read): nothing was requested")
                return 3
            fetch = live_fetch()
        except Exception as exc:                                # noqa: BLE001
            print(f"cannot pull: {type(exc).__name__}: {str(exc)[:120]}")
            return 3
    st = na.load_state()
    accounts = na.load_accounts()
    try:
        sent = na.merge_sent(na.sent_index_for(acct, na.now_et()) for acct in accounts)
    except Exception as exc:                                    # noqa: BLE001 - without Sent we cannot tell what was already written: stage nothing
        print(f"Gmail Sent unreadable ({type(exc).__name__}): nothing staged")
        return 3
    queue = na.load_queue()
    ctx_live = na.Context.build(st, sent, check_dns=True)
    ctx_cheap = na.Context.build(st, sent, check_dns=False)
    seen = load_seen()
    deadline = now + timedelta(minutes=float(cfg["max_minutes"]))
    rep = run(cfg, fetch, now, st, seen, queue, ctx_live, ctx_cheap, deadline=deadline)
    path = write_report(rep, now, cfg)
    summary = {"at": na.utc_iso(now), "pulled": rep.pulled, "flagged": rep.flagged, "staged": len(rep.staged), "refused": len(rep.refused), "calls": len(rep.calls),
               "errors": rep.errors, "report": str(path.name)}
    if not a.dry_run:
        save_seen(seen, now)
        if a.stage_queue and rep.staged:
            summary["added_to_queue"] = stage_into_queue(rep.staged, hold=True)
            if a.auto_release:
                summary["released"] = len(release_staged(now.astimezone(ET).strftime("%Y%m%d"), a.auto_release))
        if clean:
            res = auto_release_clean(now.astimezone(ET).strftime("%Y%m%d"), limit=release_limit, now=now, st=st, ctx=ctx_live, dry_run=False, weekdays_only=not a.release_weekends)
            summary["released_clean"] = len(res["released"])
            summary["stayed_held"] = res["counts"]
        SNIPER_DIR.mkdir(parents=True, exist_ok=True)
        na.atomic_write_json(LAST_RUN_PATH, summary)
    if clean and a.dry_run:                                  # the dry run judges the openers it would have staged, in memory, and writes nothing
        res = auto_release_clean(now.astimezone(ET).strftime("%Y%m%d"), limit=release_limit, now=now, st=st, ctx=ctx_live, extra=rep.staged, dry_run=True, weekdays_only=not a.release_weekends)
        print_release(res)
    print(json.dumps(summary, indent=1))
    if clean and not a.dry_run:
        print_release(res)
    return 0


def _clean_only(now: datetime, limit: int, dry_run: bool, weekends: bool) -> int:
    """`--auto-release-clean` with no pull: judge and release today's held sniper openers already in the queue."""
    st = na.load_state()
    try:
        sent = na.merge_sent(na.sent_index_for(acct, na.now_et()) for acct in na.load_accounts())
    except Exception as exc:                                    # noqa: BLE001 - without Sent we cannot tell what was already written: release nothing
        print(f"Gmail Sent unreadable ({type(exc).__name__}): nothing released")
        return 3
    ctx = na.Context.build(st, sent, check_dns=True)
    res = auto_release_clean(now.astimezone(ET).strftime("%Y%m%d"), limit=limit, now=now, st=st, ctx=ctx, dry_run=dry_run, weekdays_only=not weekends)
    print_release(res)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
