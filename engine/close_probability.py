"""Close-probability priority ranker: which unsent deals the sender should write to first.

`score(c)` reads one queue item or one refill candidate and returns {"score": 0-100, "boost", "tier", "reasons", "parts"}. It rewards what
closes fast on a $500 / $1,000 refundable EMD: an ask inside the band a small deposit fits, a listing that has sat or been cut, a seller with
a reason to take a cash offer, verified cash buyers in the ZIP for the exit, dual-exit numbers that reach, an address we may write to, and a
Tier-1 market. Every point comes with a reason line ("+20 price: ..."), and "parts" names each component's points, so a ranking can always
be explained. Nothing here sends, gates or holds anything: the sender's own gates still decide what may go.

Components (default points; config/pilot_policy.yaml `ranker:` may change them, see below):
  price       ask in the ideal band 50,000-195,000 = 20; 195,000-230,000 = 10; under 50,000 = 4 (land / demolition risk); above = 0
  dom         60+ days on market = 15; 45-59 = 8 (the stated days, aged by the days since the item was queued, or the listing date).
              A research-pack or refill item with neither days nor a cut on record gets the 8: it passed the import screen (45+ days on
              market OR a price cut), and the research-pack items keep neither number.
  cuts        one price cut = 8; two or more (or 10%+ off the original price) = 12; back on the market = +5; at most 15 together
  signals     at most 25 together: estate / probate 8, tax delinquent or a tax sale 8, tired landlord (tenant-occupied AND an absentee
              owner) 7, vacant 6, code violations 6, "as-is" / "cash only" / "investor special" / fixer wording 6, out-of-state owner 5,
              absentee owner 4, private individual seller 4 (a non-institutional company 2), owner of 10+ years 2. Read from the listing's
              own words (negation-aware: "not vacant", "no back taxes", "Probate Listing: No" never count), its MLS detail lines and the
              item's public_data (engine/public_data_enricher.py: parcel facts, boosts, distress rows).
  buyers      verified cash buyers whose market or buy box covers the ZIP, log-scaled: 10 x log2(1 + n) / log2(1 + 24), at most 10
              (a market-wide buyer covers the investor ZIPs the policy lists for its market; other ZIPs count only buyers naming them)
  exit        underwriting reach >= 0.70 and viable = +12; reach under 0.55 = -10 (engine/offer_math.dec2026_dual_exit numbers)
  contact     a SAFE_TO_EMAIL address = 6; SMS only (catch-all with a phone) = 2
  market      a Tier-1 market (Cincinnati, Columbus, Indianapolis) = 3; Tier 2 (Cleveland, Akron, Dayton, Milwaukee, Detroit) = 0; Tier 3
              (the spillover markets Memphis and Birmingham) = 0. A tier N market scores the weight tier<N>_market, 0 when none is set.
  penalties   retail wording without a distress word (move-in ready, fully renovated, new construction) -15; 2-4 units with no living area
              on record -8; "no wholesalers / no assignments" -10; a blocked seller category on record (REO, short sale, government,
              relocation, an institutional owner) -30
The sum is clamped to 0-100. tier = "A" (70+), "B" (50+), "C" (30+) or "D": a band of the score, not the market tier.

The policy's optional `ranker:` section (every key optional; a missing or out-of-range value keeps the default; ranker_problems() lists
what was ignored; markets.<key>.tier (1, 2 or 3) is read from the markets themselves):
    ranker:
      price_band: {min: 50000, max: 195000}       # also accepted as ideal_price / ideal_price_band / ideal_band, {min, max} or [lo, hi]
      price_partial_max: 230000                   # default: the listing screen's listing.price.max
      dom_strong: 60                              # thresholds (days)
      dom_partial: 45
      cut_deep_share: 0.10                        # off the original list price, scored like two cuts
      buyer_density_full: 24                      # buyers in a ZIP for the full density points
      reach_strong: 0.70                          # dual-exit reach thresholds
      reach_weak: 0.55
      bands: {A: 70, B: 50, C: 30}
      weights: {price_ideal: 20, price_partial: 10, price_low: 4, days_full: 15, days_partial: 8, price_cut: 8, price_cuts_multi: 12,
                back_on_market: 5, cuts_cap: 15, estate: 8, tax_delinquent: 8, tired_landlord: 7, vacant: 6, code_violation: 6,
                distress_wording: 6, out_of_state: 5, absentee: 4, private_seller: 4, entity_seller: 2, long_held: 2, signals_cap: 25,
                buyer_density: 10, exit_strong: 12, exit_weak: -10, contact_safe: 6, contact_sms: 2, tier1_market: 3, tier2_market: 0,
                tier3_market: 0, retail: -15, multi_no_sqft: -8, no_wholesale: -10, blocked: -30}

Scale against the sender's other boosts: the sender sorts by `boost` first (scripts/national_autopilot.rank_items). rerank_queue sets
boost = score on research-pack and refill items. The sniper's own boosts (scripts/bom_price_drop_sniper.SIGNAL_BOOST) are 30 STALE,
40 DROP10, 60 DROP15, 80 DROP20 and 100 BOM, plus 10 for distress words and 5 for 2-4 units (30-115; the live queue holds 40-115), and
engine/free_lead_sourcing.opener_boost gave 30-60. So a ranked item scoring 61+ goes ahead of a sniper DROP15, 81+ ahead of a DROP20,
and nothing ranked here passes a sniper house that just came back on the market with distress words (110-115).

`buyer_density_by_zip()` counts distinct verified cash buyers per ZIP from the buyer registry (state/verified_buyers.json), the partner
queue and any extra rows (engine/buyer_sourcing.discover_repeat_buyers). `rerank_queue(now)` re-scores unsent research-pack and refill
items under the sender's queue lock and writes ONLY boost / close_score / close_reasons (scripts/queue_ops.py rerank).
"""
from __future__ import annotations

import copy
import json
import math
import os
import re
import statistics
import sys
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
ET = ZoneInfo("America/New_York")

# engine/email_verifier.py's verdicts (copied, not imported: this module loads nothing that sends or calls a network)
SAFE = "SAFE_TO_EMAIL"
CATCH_ALL = "CATCH_ALL_OR_SMS_ONLY"
INVALID = "INVALID_BLOCKED"
FAIL_CLOSED = "UNVERIFIED_FAIL_CLOSED"

DEFAULT_SOURCES = ("research_pack", "free_lead_sourcing")
# Items of these sources passed the listing screen at import (45+ days on market OR a price cut: scripts/import_research_pack.screen_problem,
# engine/free_lead_sourcing.screen_listing), but the research-pack items keep neither the days nor the cut count. With no days and no cut on
# record, the screen itself is the evidence: the partial days-on-market points, never more.
SCREENED_SOURCES = frozenset(DEFAULT_SOURCES)
REGISTRY_NAME = "verified_buyers.json"
MAX_REASONS = 24                                   # every component's line fits (at most 23), so no penalty is ever cut off
SENT_STATUSES = ("sent", "sent_by_other", "ambiguous", "sending")      # a send record the sender counts as gone (bounced_* too)
DONE_ITEM_STATUSES = frozenset({"sent", "dead", "done", "removed", "killed"})

# Markets the code knows when the policy names no tier: Tier 1 is the pilot's three, Tier 2 the low-EMD Midwest expansion, Tier 3 the
# public-disclosure spillover markets.
DEFAULT_MARKET_TIERS = {"cincinnati": 1, "columbus": 1, "indianapolis": 1,
                        "cleveland": 2, "akron": 2, "dayton": 2, "milwaukee": 2, "detroit": 2,
                        "memphis": 3, "birmingham": 3,
                        "pontiac": 3, "macomb_south": 3, "wayne_suburbs": 3, "lansing": 3, "flint": 3, "toledo": 3, "youngstown": 3, "canton": 3, "fort_wayne": 3, "south_bend": 3, "elkhart": 3, "gary": 3, "chattanooga": 3, "knoxville": 3, "montgomery": 3, "mobile": 3, "huntsville": 3}
DEFAULT_MARKET_STATES = {"cincinnati": "OH", "columbus": "OH", "indianapolis": "IN", "cleveland": "OH", "akron": "OH", "dayton": "OH",
                         "milwaukee": "WI", "detroit": "MI", "memphis": "TN", "birmingham": "AL",
                         "pontiac": "MI", "macomb_south": "MI", "wayne_suburbs": "MI", "lansing": "MI", "flint": "MI", "toledo": "OH", "youngstown": "OH", "canton": "OH", "fort_wayne": "IN", "south_bend": "IN", "elkhart": "IN", "gary": "IN", "chattanooga": "TN", "knoxville": "TN", "montgomery": "AL", "mobile": "AL", "huntsville": "AL"}
# A market tier is a whole number 1-9 (the policy loader allows engine.quant_pricing.MARKET_TIERS, today 1-3); a tier N market scores
# the weight "tier<N>_market", 0 when the settings carry none, so a tier this module has no weight for never breaks a score.
MAX_MARKET_TIER = 9
_TIER_WEIGHT = re.compile(r"tier([1-9])_market")

# The ranker's settings. config/pilot_policy.yaml may carry a `ranker:` section with any of these keys (the same names and shapes);
# a value that is missing or out of range keeps the default below (ranker_problems() says which).
DEFAULT_WEIGHTS: dict[str, float] = {
    "price_ideal": 20, "price_partial": 10, "price_low": 4,
    "days_full": 15, "days_partial": 8,
    "price_cut": 8, "price_cuts_multi": 12, "back_on_market": 5, "cuts_cap": 15,
    "estate": 8, "tax_delinquent": 8, "tired_landlord": 7, "vacant": 6, "code_violation": 6, "distress_wording": 6,
    "out_of_state": 5, "absentee": 4, "private_seller": 4, "entity_seller": 2, "long_held": 2, "signals_cap": 25,
    "buyer_density": 10,
    "exit_strong": 12, "exit_weak": -10,
    "contact_safe": 6, "contact_sms": 2,
    "tier1_market": 3, "tier2_market": 0, "tier3_market": 0,
    "retail": -15, "multi_no_sqft": -8, "no_wholesale": -10, "blocked": -30,
}
DEFAULT_RANKER: dict[str, Any] = {
    "price_band": {"min": 50_000, "max": 195_000},      # the ask a $500 / $1,000 refundable EMD fits best
    "price_partial_max": 230_000,                       # 195,000-230,000 scores partly (the listing screen's top)
    "dom_strong": 60,
    "dom_partial": 45,
    "cut_deep_share": 0.10,                             # 10%+ off the original list price scores like two cuts
    "buyer_density_full": 24,                           # buyers in a ZIP for the full density points (log-scaled below it): market-wide
                                                        # buyers already count in every investor ZIP of their market, so the scale
                                                        # leaves room for the ZIP-named buyers (buy boxes, deed records) on top
    "reach_strong": 0.70,
    "reach_weak": 0.55,
    "bands": {"A": 70, "B": 50, "C": 30},
    "weights": dict(DEFAULT_WEIGHTS),
}
RANKER_KEYS = tuple(DEFAULT_RANKER)
_BAND_ALIASES = ("price_band", "ideal_price", "ideal_price_band", "ideal_band")


# =============================================================================================================================
# small pure helpers
# =============================================================================================================================
def _num(value: Any) -> float | None:
    """A finite number from a number or a money / count string ("$120,000", "1,200"); None for anything else (never a bool)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if math.isfinite(f) else None
    text = re.sub(r"[$,\s]", "", str(value))
    if not re.fullmatch(r"-?\d+(?:\.\d+)?", text):
        return None
    f = float(text)
    return f if math.isfinite(f) else None


def _dig(data: Any, *path: str) -> Any:
    cur = data
    for key in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
    return cur


def _money(x: float) -> str:
    return f"${x:,.0f}"


def _zip5(value: Any) -> str:
    z = re.sub(r"\D", "", str(value or ""))[:5]
    return z if len(z) == 5 else ""


def _market_key(text: Any) -> str:
    """"Cincinnati, OH" / "Columbus" / "st_louis" -> "cincinnati" / "columbus" / "st_louis"."""
    head = str(text or "").split(",")[0]
    return re.sub(r"[^a-z0-9]+", "_", head.strip().lower()).strip("_")


def _as_aware(now: datetime | None) -> datetime | None:
    if now is None:
        return None
    return now if now.tzinfo else now.replace(tzinfo=ET)


def _parse_day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value or "").strip()[:10])
    except ValueError:
        return None


def _parse_ts(value: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value or "").strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# =============================================================================================================================
# settings
# =============================================================================================================================
def _band_pair(raw: Any) -> tuple[float | None, float | None]:
    if isinstance(raw, dict):
        return _num(raw.get("min", raw.get("low"))), _num(raw.get("max", raw.get("high")))
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        return _num(raw[0]), _num(raw[1])
    return None, None


def _ranker_section(policy: dict[str, Any] | None) -> dict[str, Any]:
    sec = (policy or {}).get("ranker") if isinstance(policy, dict) else None
    return sec if isinstance(sec, dict) else {}


def _settings_and_problems(policy: dict[str, Any] | None) -> tuple[dict[str, Any], list[str]]:
    sec = _ranker_section(policy)
    out = copy.deepcopy(DEFAULT_RANKER)
    problems: list[str] = []
    known = set(RANKER_KEYS) | set(_BAND_ALIASES)
    problems += [f"ranker.{k}: unknown key" for k in sec if k not in known]
    band_key = next((k for k in _BAND_ALIASES if k in sec), None)
    if band_key:
        lo, hi = _band_pair(sec[band_key])
        if lo is not None and hi is not None and 1_000 <= lo < hi <= 2_000_000:
            out["price_band"] = {"min": lo, "max": hi}
        else:
            problems.append(f"ranker.{band_key}: needs min < max between 1,000 and 2,000,000")
    pmax = _num(sec.get("price_partial_max")) if "price_partial_max" in sec else None
    if "price_partial_max" in sec:
        if pmax is not None and pmax >= out["price_band"]["max"] and pmax <= 3_000_000:
            out["price_partial_max"] = pmax
        else:
            problems.append("ranker.price_partial_max: must be at or above the band's max")
    elif out["price_partial_max"] < out["price_band"]["max"]:
        out["price_partial_max"] = out["price_band"]["max"]
    listing_max = _num(_dig(policy, "listing", "price", "max")) if isinstance(policy, dict) else None
    if "price_partial_max" not in sec and listing_max is not None and listing_max >= out["price_band"]["max"]:
        out["price_partial_max"] = listing_max                 # the listing screen's top, when the ranker states no partial band
    for key, lo, hi in (("dom_strong", 1, 3650), ("dom_partial", 0, 3650), ("buyer_density_full", 1, 1000),
                        ("cut_deep_share", 0.01, 0.9), ("reach_strong", 0.05, 3.0), ("reach_weak", 0.0, 3.0)):
        if key not in sec:
            continue
        n = _num(sec[key])
        if n is not None and lo <= n <= hi:
            out[key] = n
        else:
            problems.append(f"ranker.{key}={sec[key]!r} is outside {lo:g}..{hi:g}")
    if out["dom_partial"] > out["dom_strong"]:
        problems.append("ranker: dom_partial is above dom_strong (both reset)")
        out["dom_strong"], out["dom_partial"] = DEFAULT_RANKER["dom_strong"], DEFAULT_RANKER["dom_partial"]
    if out["reach_weak"] >= out["reach_strong"]:
        problems.append("ranker: reach_weak must be below reach_strong (both reset)")
        out["reach_strong"], out["reach_weak"] = DEFAULT_RANKER["reach_strong"], DEFAULT_RANKER["reach_weak"]
    bands = sec.get("bands")
    if bands is not None:
        vals = {k: _num(bands.get(k)) for k in ("A", "B", "C")} if isinstance(bands, dict) else {}
        if vals and all(v is not None for v in vals.values()) and 100 >= vals["A"] > vals["B"] > vals["C"] >= 0:
            out["bands"] = vals
        else:
            problems.append("ranker.bands: needs 100 >= A > B > C >= 0")
    weights = sec.get("weights")
    if weights is not None:
        if not isinstance(weights, dict):
            problems.append("ranker.weights: not a mapping")
        else:
            for k, v in weights.items():
                if k not in DEFAULT_WEIGHTS and not _TIER_WEIGHT.fullmatch(str(k)):      # any tier<N>_market is a market-tier weight
                    problems.append(f"ranker.weights.{k}: unknown weight")
                    continue
                n = _num(v)
                if n is None or not -100 <= n <= 100:
                    problems.append(f"ranker.weights.{k}={v!r} is outside -100..100")
                    continue
                out["weights"][k] = n
    return out, problems


def ranker_settings(policy: dict[str, Any] | None = None) -> dict[str, Any]:
    """The ranker's settings: DEFAULT_RANKER with the policy's valid `ranker:` values on top (policy None = the active pilot policy)."""
    return _settings_and_problems(_policy() if policy is None else policy)[0]


def ranker_problems(policy: dict[str, Any] | None = None) -> list[str]:
    """What in the policy's `ranker:` section was ignored (an empty list = every value was used)."""
    return _settings_and_problems(_policy() if policy is None else policy)[1]


def _policy() -> dict[str, Any]:
    """engine.quant_pricing.pilot_policy() (the raw active policy); {} when it can't be read: the defaults apply."""
    try:
        from engine import quant_pricing as qp
        pol = qp.pilot_policy()
    except Exception:                                       # noqa: BLE001 - a broken policy never stops the ranking: defaults apply
        return {}
    return pol if isinstance(pol, dict) else {}


# =============================================================================================================================
# markets
# =============================================================================================================================
def _policy_markets(policy: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """{key: {"tier", "zips", "fips", "label"}} from the raw policy (markets.<key>: state, county, fips, zips, tier) or the refill's
    normalized form (key / label / county_fips / zips)."""
    raw = (policy or {}).get("markets") if isinstance(policy, dict) else None
    pairs: list[tuple[str, Any]] = []
    if isinstance(raw, dict):
        pairs = [(str(k), v) for k, v in raw.items()]
    elif isinstance(raw, list):
        pairs = [(str(v.get("key") or v.get("label") or v.get("city") or ""), v) for v in raw if isinstance(v, dict)]
    out: dict[str, dict[str, Any]] = {}
    for key, m in pairs:
        if not isinstance(m, dict):
            continue
        k = _market_key(key)
        if not k:
            continue
        zips = [z for z in (_zip5(x) for x in (m.get("zips") or [])) if z]
        tier = m.get("tier")
        tier = (int(tier) if isinstance(tier, int) and not isinstance(tier, bool) and 1 <= tier <= MAX_MARKET_TIER
                else DEFAULT_MARKET_TIERS.get(k))
        fips = re.sub(r"\D", "", str(m.get("fips") or m.get("county_fips") or ""))
        state = str(m.get("state") or "").strip().upper()
        out[k] = {"tier": tier, "zips": zips, "fips": fips if len(fips) == 5 else "", "label": _market_key(m.get("label") or k),
                  "state": state if re.fullmatch(r"[A-Z]{2}", state) else ""}
    return out


def market_of(c: dict[str, Any], policy: dict[str, Any] | None) -> tuple[str | None, int | None]:
    """(market key, tier) for an item: its market / market_label / city named as a market in the same state (Columbus, IN is not
    Columbus, OH), else its ZIP inside a market's ZIP list, else its county FIPS. The policy's `tier` wins; DEFAULT_MARKET_TIERS
    otherwise. (None, None) when nothing matches."""
    markets = _policy_markets(policy)
    names = [_market_key(c.get(k)) for k in ("market", "market_label", "city")]
    state = str(c.get("state") or "").strip().upper()
    for name in names:
        if not name:
            continue
        for key, m in markets.items():
            if name in (key, m["label"]) and not (state and m["state"] and state != m["state"]):
                return key, m["tier"]
    z = _zip5(c.get("zip"))
    if z:
        for key, m in markets.items():
            if z in m["zips"]:
                return key, m["tier"]
    fips = re.sub(r"\D", "", str(c.get("county_fips") or ""))
    if len(fips) == 5:
        for key, m in markets.items():
            if m["fips"] == fips:
                return key, m["tier"]
    for name in names:
        if name in DEFAULT_MARKET_TIERS and not (state and state != DEFAULT_MARKET_STATES[name]):
            return name, DEFAULT_MARKET_TIERS[name]
    return None, None


# =============================================================================================================================
# the listing's words, negation-aware
# =============================================================================================================================
_BREAK = re.compile(r"[.;!?\n\r,•|()\[\]]")
_NEG_WORDS = frozenset({"not", "no", "never", "non", "without", "nor", "none", "zero", "neither", "isnt", "arent", "wasnt", "werent",
                        "doesnt", "dont", "didnt", "wont", "cannot", "cant", "hasnt", "havent", "hadnt", "shouldnt", "wouldnt", "couldnt",
                        "aint"})
_NEG_PHRASE = re.compile(r"(?i)\b(?:free\s+of|clear\s+of|no\s+longer|rather\s+than|instead\s+of)\b(?:\s+[\w'’-]+){0,3}\s*$")
# a negation word followed by one of these is a marketing idiom, not a denial ("don't miss", "won't last", "you won't believe")
_IDIOM_AFTER_NEG = frozenset({"miss", "last", "beat", "believe", "find", "wait", "hesitate", "delay", "pass", "worry", "forget", "overlook",
                              "regret", "want"})
_HYPOTHETICAL = frozenset({"need", "needs", "needing", "needed", "require", "requires", "required", "could", "would", "can", "should",
                           "must", "will", "potential", "potentially", "possible", "candidate", "once", "make", "become", "bring", "turn",
                           "waiting", "awaiting", "if", "until", "be"})
# a renovation phrase about one system or room ("recently updated furnace", "fully remodeled kitchen") is not a finished house
_COMPONENT_AFTER = re.compile(r"(?i)^\s+(?:[\w'’-]+\s+){0,1}(?:roofs?|furnaces?|hvac|a/c|ac|air\s+conditioning|electrical|electric|panel|"
                              r"plumbing|windows?|water\s+heaters?|siding|gutters?|porch|deck|driveway|fence|boiler|sewer|kitchens?|"
                              r"bath(?:room)?s?|floors?|flooring|carpets?|appliances|basement)\b")
_COMPONENT_BEFORE = re.compile(r"(?i)\b(?:roofs?|furnaces?|hvac|a/c|air\s+conditioning|electrical|electric|panel|plumbing|windows?|"
                               r"water\s+heaters?|siding|gutters?|boiler|sewer|kitchens?|bath(?:room)?s?|floors?|flooring|basement)"
                               r"(?:\s+(?:system|systems|unit|units))?\s+(?:was|were|is|are|has\s+been|have\s+been|had\s+been)\s*$")
_SEPARATED_NO = re.compile(r"(?i)^\s*[:=\-–—?]+\s*(?:no|n|none|false|0)\b")
_AFTER_NOT_DONE = re.compile(r"(?i)^\s*(?:is\s+|are\s+)?(?:needed|required|necessary)\b")


def _clause_words(text: str, start: int, n: int = 5) -> tuple[list[str], str]:
    """The last `n` words before `start` inside the same clause (a . ; ! ? comma or line break ends a clause), normalized
    ("isn't" -> "isnt"), and the clause text itself."""
    seg = text[max(0, start - 160):start]
    cut = max((m.end() for m in _BREAK.finditer(seg)), default=0)
    seg = seg[cut:]
    words = [w.lower().replace("'", "").replace("’", "") for w in re.findall(r"[A-Za-z][A-Za-z'’]*", seg)]
    return words[-n:], seg


def _negated(text: str, m: re.Match[str]) -> bool:
    """Is this match denied: a negation among the 4 words before it in its clause ("not vacant", "no back taxes", "isn't an estate
    sale"), "free of" / "no longer" before it, or a separator and a no right after it on its line ("Vacant: No", "probate - no")?"""
    words, seg = _clause_words(text, m.start())
    for i in range(max(0, len(words) - 4), len(words)):
        if words[i] in _NEG_WORDS and not (i + 1 < len(words) and words[i + 1] in _IDIOM_AFTER_NEG):
            return True
    if _NEG_PHRASE.search(seg):
        return True
    line = text[m.end():m.end() + 24].split("\n")[0]
    return bool(_SEPARATED_NO.match(line))


def _hypothetical(text: str, m: re.Match[str]) -> bool:
    """Is a finished-house phrase only a wish ("needs to be fully renovated", "could be move-in ready", "full renovation needed"), or
    about one system or room rather than the house ("recently updated furnace", "the electrical system was completely updated")?"""
    words, seg = _clause_words(text, m.start(), n=4)
    after = text[m.end():m.end() + 40]
    return (any(w in _HYPOTHETICAL for w in words) or bool(_AFTER_NOT_DONE.match(after) or _COMPONENT_AFTER.match(after))
            or bool(_COMPONENT_BEFORE.search(seg)))


def _found(pattern: re.Pattern[str], text: str, *, negation: bool = True) -> list[str]:
    """Every match of `pattern` in `text` that is not denied (lower-case, in order, each once)."""
    out: list[str] = []
    for m in pattern.finditer(text):
        if negation and _negated(text, m):
            continue
        hit = " ".join(m.group(0).lower().split())
        if hit not in out:
            out.append(hit)
    return out


_ESTATE = re.compile(
    r"(?i)\bprobate\b|\b(?:estate|probate)\s+sale\b|\b(?:an|the|this|an?\s+heirs?['’]?)\s+estate\b(?!\s+(?:agent|broker|office|team|"
    r"group|company|professional|license))|(?<!real\s)(?<!real-)\bestate\s+(?:of|settlement|situation|listing)\b|"
    r"\bheirs?\b|\bexecut(?:or|rix)\b|\bpersonal\s+representative\b|\binherited\b|\bdeceased\b|\bpassed\s+away\b")
_VACANT = re.compile(r"(?i)\bvacant\b(?![\s-]+(?:lot|lots|land|parcel|acre|acres|acreage)\b)|\bunoccupied\b|"
                     r"\bempty\s+(?:house|home|property)\b|\bboarded(?:\s+up)?\b|\bsits?\s+empty\b|\bvacated\b")
_TENANT = re.compile(
    r"(?i)\btenant[\s-]+occupied\b|\btenants?\s+(?:in\s+place|on\s+(?:a\s+)?lease|pays?|paying|currently|will\s+stay|would\s+like\s+to\s+stay|"
    r"(?:has|have)\s+been)\b|\b(?:currently|presently)\s+(?:rented|leased|occupied\s+by\s+(?:a\s+)?tenants?)\b|"
    r"\b(?:rented|leased)\s+(?:for|at|until|through|thru)\b|\blease\s+(?:in\s+place|expires|ends|through|thru|until)\b|"
    r"\bmonth[\s-]+to[\s-]+month\b|\bsection\s*8\b|\bexisting\s+(?:tenants?|leases?)\b|\boccupied\s+by\s+(?:a\s+)?tenants?\b|"
    r"\bdo\s+not\s+disturb\s+(?:the\s+)?(?:tenants?|occupants?)\b")
_TIRED_LANDLORD = re.compile(r"(?i)\btired\s+landlord\b|\bretiring\s+landlord\b|\blandlord\s+(?:is\s+)?(?:retiring|exiting|done|tired)\b")
_ABSENTEE = re.compile(r"(?i)\babsentee\b")
_OUT_OF_STATE = re.compile(r"(?i)\bout[\s-]+of[\s-]+(?:state|town)\s+(?:owner|seller|landlord)\b|"
                           r"\b(?:owner|seller|landlord)\s+(?:lives|resides|living|residing|located)\s+out[\s-]+of[\s-]+(?:state|town)\b")
_TAX = re.compile(r"(?i)\b(?:back|delinquent|unpaid|past[\s-]+due)\s+(?:property\s+|real\s+estate\s+)?taxes\b|"
                  r"\btax\s+(?:liens?|sale|foreclosure|certificate|delinquen(?:t|cy))\b|\btaxes\s+(?:owed|are\s+(?:delinquent|past\s+due|behind))\b")
_CODE = re.compile(r"(?i)\b(?:code|city|housing|building|zoning)\s+(?:violations?|citations?|orders?)\b|\bcondemned\b|\bcondemnation\b|"
                   r"\bunsafe\s+(?:structure|building)\b")
_AS_IS = re.compile(r"(?i)\bas[\s-]?is[\s-]+where[\s-]?is\b|\bas-is\b|"
                    r"\b(?:sold|selling|being\s+sold|offered|sale|sells|listed|purchased?|bought|conveyed)\s+(?:strictly\s+|in\s+)?[\"'“]?as\s+is\b|"
                    r"\bas\s+is\s+(?:condition|sale|basis|only|property)\b|\bas\s+is[\"'”]?(?=\s*(?:[.,;!)\n]|$))")
_CASH_ONLY = re.compile(r"(?i)\bcash\s+(?:only|buyers?\s+only|offers?\s+only|sales?\s+only|or\s+hard\s+money\s+only)\b|\bonly\s+cash\b")
_INVESTOR_WORDS = re.compile(
    r"(?i)\binvestors?['’]?\s+special\b|\b(?:attention|calling\s+(?:all\s+)?)\s+investors?\b|\bgreat\s+(?:for|opportunity\s+for)\s+(?:an?\s+)?"
    r"investors?\b|\binvestors?\s+(?:welcome|dream|delight|alert|opportunity)\b|\bhandyman(?:['’]s)?\s+special\b|\bfixer[\s-]*upper\b|"
    r"\bfixer\b|\bneeds?\s+(?:some\s+|a\s+lot\s+of\s+|lots\s+of\s+|a\s+little\s+|major\s+)?(?:work|tlc|repairs?|rehab|updating|updates|"
    r"love|renovation|(?:a\s+)?(?:full\s+|total\s+|complete\s+)?rehab|everything)\b|\btlc\b|\bsweat\s+equity\b|"
    r"\bbring\s+your\s+(?:contractor|tools|vision|imagination)\b|\bmotivated\s+sellers?\b|\bmust\s+sell\b")
_RETAIL = re.compile(
    r"(?i)\bmove[\s-]?in[\s-]+ready\b|\bturn[\s-]?key\b|\b(?:fully|completely|totally|newly|beautifully|tastefully|professionally|"
    r"recently|freshly|extensively)\s+(?:renovated|remodell?ed|rehabbed|restored|updated|redone)\b|\bnew\s+construction\b|"
    r"\bnewly\s+(?:built|constructed)\b|\bbrand[\s-]+new\s+(?:home|house|construction|build)\b|\bnothing\s+to\s+do\s+but\s+move\s+in\b|"
    r"\b(?:total|full|complete|gut)\s+(?:renovation|rehab|remodel)\s+(?:completed|done|finished)\b")
_NO_WHOLESALE = re.compile(
    r"(?i)\bno\s+(?:wholesalers?|wholesaling|assignments?|assignment\s+of\s+contracts?|contract\s+assignments?|investors?)\b|"
    r"\b(?:wholesalers?|assignments?|assignment\s+of\s+contracts?)\s+(?:are\s+|will\s+)?(?:not\s+(?:be\s+)?(?:accepted|allowed|permitted|"
    r"considered|entertained))\b|\bnot\s+(?:accepting|open\s+to|interested\s+in|working\s+with)\s+(?:wholesalers?|assignments?)\b|"
    r"\b(?:owner[\s-]+occupants?|end[\s-]+buyers?)\s+only\b")
_MULTI_WORDS = re.compile(r"(?i)\bduplex\b|\btriplex\b|\b(?:four|4)[\s-]?plex\b|\bquad(?:ru)?[\s-]?plex\b|\b(?:two|three|four|2|3|4)[\s-]+family\b"
                          r"(?!\s+rooms?)|\b(?:two|three|four|2|3|4)[\s-]+units?\b|\bmulti[\s-]?family\b")
_MULTI_COUNT = (
    (4, re.compile(r"(?i)\b(?:four|4)[\s-]?plex\b|\bquad(?:ru)?[\s-]?plex\b|\b(?:four|4)[\s-]+(?:family|units?)\b(?!\s+rooms?)")),
    (3, re.compile(r"(?i)\btriplex\b|\b(?:three|3)[\s-]+(?:family|units?)\b(?!\s+rooms?)")),
    (2, re.compile(r"(?i)\bduplex\b|\b(?:two|2)[\s-]+(?:family|units?)\b(?!\s+rooms?)")),
)
_BOM_TEXT = re.compile(r"(?i)\bback\s+on\s+(?:the\s+)?market\b")
_BLOCKED_VALUE = re.compile(r"(?i)\bgovernment\b|\bcorporate\b|\brelocation\b|\bbank[\s-]*owned\b|\blender[\s-]*owned\b|\breo\b|\bhud\b|"
                            r"\bauction\b|\bforeclos\w*|\breceivership\b|\bshort\s+sale\b(?!\s*[-:]\s*no\b)|\bthird[\s-]+party\s+approval\b")
_OWNER_ESTATE = re.compile(r"(?i)\bestate\s+of\b|\bheirs?\b|\bdeceased\b|\bexecut(?:or|rix)\b")
_YES = re.compile(r"(?i)^\s*(?:y|yes|true|1)\b")


def _details(c: dict[str, Any]) -> tuple[dict[str, str], list[str]]:
    """The listing's MLS detail lines ("Days on Market: 74") as {lower-case key: value} and the raw lines, from the item's audit.raw
    and a candidate's raw (the first value of a key wins)."""
    kv: dict[str, str] = {}
    lines: list[str] = []
    for raw in (_dig(c, "audit", "raw"), c.get("raw")):
        details = raw.get("details") if isinstance(raw, dict) else None
        for d in details if isinstance(details, list) else []:
            texts = d.get("text") if isinstance(d, dict) else d
            for t in [texts] if isinstance(texts, str) else texts if isinstance(texts, list) else []:
                if not isinstance(t, str):
                    continue
                lines.append(t)
                key, sep, val = t.partition(":")
                if sep and key.strip():
                    kv.setdefault(key.strip().lower(), val.strip())
    return kv, lines


def _tags(c: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    for raw in (_dig(c, "audit", "raw"), c.get("raw")):
        for t in (raw.get("tags") if isinstance(raw, dict) else None) or []:
            out.add(str(t).strip().lower())
    return out


def _flags(c: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for raw in (c.get("raw"), _dig(c, "audit", "raw")):
        f = raw.get("flags") if isinstance(raw, dict) else None
        if isinstance(f, dict):
            out.update({k: v for k, v in f.items() if v is not None})
    return out


def listing_text(c: dict[str, Any]) -> str:
    """Every piece of the listing's own wording an item or a candidate carries: its description (the candidate's, the raw record's, the
    item's audit copy), a seller-signal line and the distress keywords, each once."""
    parts: list[str] = []
    for v in (c.get("description"), _dig(c, "raw", "description", "text"), _dig(c, "audit", "raw", "description", "text"),
              c.get("seller_signal"), c.get("signal"), c.get("listing_text")):
        if isinstance(v, str) and v.strip():
            parts.append(v.strip())
    words = c.get("distress")
    if isinstance(words, (list, tuple)):
        joined = ". ".join(str(w).strip() for w in words if str(w or "").strip())
        if joined:
            parts.append(joined)
    return "\n".join(dict.fromkeys(parts))[:20_000]


# =============================================================================================================================
# facts
# =============================================================================================================================
def _first_num(c: dict[str, Any], keys: Iterable[str]) -> float | None:
    for k in keys:
        n = _num(c.get(k))
        if n is not None:
            return n
    return None


def _dom(c: dict[str, Any], kv: dict[str, str], now: datetime | None) -> tuple[int | None, str]:
    """Days on market now: the stated count (aged by the whole days since the item was queued, when it was), or the days since the
    listing / on-market date, whichever is larger. (None, "") when neither is on record."""
    stated = _first_num(c, ("dom", "days_on_market", "days_on_mls"))
    if stated is None:
        stated = _num(kv.get("days on market"))
    if stated is None:
        stated = _num(_dig(c, "sniper", "metrics", "dom"))
    best: float | None = None
    how = ""
    aware = _as_aware(now)
    if stated is not None and stated >= 0:
        best, how = stated, "stated"
        added = _parse_ts(c.get("added"))
        if aware is not None and added is not None and added <= aware:
            aged = stated + (aware - added).days
            if aged > best:
                best, how = aged, "stated, aged since it was queued"
    if aware is not None:
        for key in ("on market date", "listing date"):
            day = _parse_day(kv.get(key))
            if day is None:
                continue
            since = (aware.astimezone(ET).date() - day).days
            if 0 <= since <= 3650 and (best is None or since > best):
                best, how = float(since), f"since its {key}"
    return (int(best), how) if best is not None else (None, "")


def _cuts(c: dict[str, Any], kv: dict[str, str], tags: set[str], ask: float | None, text: str) -> dict[str, Any]:
    """Price cuts and a return to the market: {"cuts": count known (0 = none seen), "multi": 2+ cuts, "deep": share off the original
    price or None, "bom": back on the market, "why": [...]}."""
    why: list[str] = []
    count = 0
    for k in ("price_cuts", "cuts", "price_cut_count", "price_reductions"):
        n = _num(c.get(k))
        if n is not None and n >= 1:
            count = max(count, int(n))
            why.append(f"{int(n)} cut(s) on record")
            break
    pc = c.get("price_cut")
    if pc is True and count == 0:
        count = 1
        why.append("a cut on record")
    elif not isinstance(pc, bool) and _num(pc) is not None and _num(pc) >= 1:
        count = max(count, int(_num(pc)))
    orig = _first_num(c, ("original_list_price",))
    if orig is None:
        orig = _num(kv.get("original list price"))
    deep = None
    if orig and ask and 0.5 <= ask / orig < 1.0:
        deep = 1 - ask / orig
        count = max(count, 1)
        why.append(f"{deep:.0%} under the original list price")
    change = str(kv.get("major change type") or "").lower().replace(" ", "")
    if "pricereduc" in change and count == 0:
        count = 1
        why.append("the MLS shows a price reduction")
    amt = _num(_dig(c, "raw", "last_price_change_amount"))
    if amt is not None and amt < 0 and count == 0:
        count = 1
        why.append("a negative last price change")
    if "price_reduced" in tags and count == 0:
        count = 1
        why.append("tagged price-reduced")
    raw_sigs = _dig(c, "sniper", "signals") or c.get("signals") or []
    sigs = [s.upper() for s in raw_sigs if isinstance(s, str)] if isinstance(raw_sigs, (list, tuple)) else []
    if count == 0 and any(s.startswith("DROP") for s in sigs):
        count = 1
        why.append("a sniper price-drop signal")
    bom = bool(c.get("back_on_market") is True or "BOM" in sigs or "backonmarket" in change
               or str(kv.get("source listing status") or "").lower().replace(" ", "") == "backonmarket" or _found(_BOM_TEXT, text))
    return {"cuts": count, "deep": deep, "bom": bom, "why": why}


def _units(c: dict[str, Any], kv: dict[str, str], text: str) -> int | None:
    for n in (_first_num(c, ("units",)), _num(kv.get("number of units")), _num(_dig(c, "underwriting", "rental_detail", "units"))):
        if n is not None and n >= 1 and n == int(n):
            return int(n)
    subtype = f"{kv.get('property subtype', '')} {kv.get('source property type', '')} {c.get('property_type') or ''}"
    subtype = re.sub(r"(?i)\b\d\s*(?:-|to)\s*\d\s+units?\b", "multi", subtype)      # an MLS category ("Multi Fam 2-4 units"), not a count
    for count, rx in _MULTI_COUNT:
        if rx.search(subtype) or any(not _negated(text, m) for m in rx.finditer(text)):
            return count
    if _MULTI_WORDS.search(subtype) or re.search(r"(?i)multi[_\s-]?fam|duplex_triplex|residential\s*income", subtype):
        return 2
    return None


def _living_area(c: dict[str, Any], kv: dict[str, str]) -> float | None:
    for n in (_first_num(c, ("sqft", "living_area", "living_sqft")), _num(kv.get("total square feet living")), _num(kv.get("living area")),
              _num(_dig(c, "public_data", "parcel", "sqft"))):
        if n is not None and n > 0:
            return n
    return None


def facts(c: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """What the score reads, gathered from every place an item or a candidate keeps it (pure: no I/O)."""
    c = c if isinstance(c, dict) else {}
    kv, _lines = _details(c)
    tags = _tags(c)
    flags = _flags(c)
    text = listing_text(c)
    pd_ = c.get("public_data") if isinstance(c.get("public_data"), dict) else {}
    parcel = pd_.get("parcel") if isinstance(pd_.get("parcel"), dict) else {}
    boosts = {str(b).strip().lower() for b in pd_.get("boosts") or [] if isinstance(b, str)}
    rows = [d for d in pd_.get("distress") or [] if isinstance(d, dict) and d.get("open")]
    kinds = {str(d.get("kind") or "").lower() for d in rows}
    ask = _first_num(c, ("ask", "list_price", "price"))
    dom, dom_how = _dom(c, kv, now)
    cuts = _cuts(c, kv, tags, ask, text)

    sig: dict[str, list[str]] = {}

    def add(code: str, why: str) -> None:
        if why not in sig.setdefault(code, []):
            sig[code].append(why)

    # estate / probate
    for hit in _found(_ESTATE, text):
        add("estate", f'the listing says "{hit}"')
    if _YES.match(kv.get("probate listing", "")):
        add("estate", "MLS: probate listing")
    for key in ("short sale", "special listing conditions"):
        if re.search(r"(?i)\bprobate\b|\bestate\b", kv.get(key, "")) and not re.search(r"(?i)\breal\s+estate\b", kv.get(key, "")):
            add("estate", f"MLS {key}: probate / estate")
    if _OWNER_ESTATE.search(kv.get("owner name", "")):
        add("estate", "the owner of record is an estate")
    if "estate" in boosts:
        add("estate", "public records: an estate owns it")
    # tax delinquency (the parcel's delinquent taxes, an open Indianapolis tax sale)
    if parcel.get("delinquent") is True or "tax_delinquent" in boosts:
        add("tax_delinquent", "public records: delinquent taxes")
    if "tax_sale" in boosts or "tax_sale" in kinds:
        add("tax_delinquent", "public records: on the tax-sale list")
    for hit in _found(_TAX, text):
        add("tax_delinquent", f'the listing says "{hit}"')
    # vacant
    for hit in _found(_VACANT, text):
        add("vacant", f'the listing says "{hit}"')
    occupant = kv.get("occupant type", "") or kv.get("occupancy", "")
    if re.search(r"(?i)\bvacant\b", occupant):
        add("vacant", "MLS occupant type: vacant")
    if "vacant" in boosts or "vacant" in kinds:
        add("vacant", "public records: on the city's vacant list")
    # tenants, absentee and out-of-state owners, a tired landlord
    tenant: list[str] = [f'the listing says "{h}"' for h in _found(_TENANT, text)]
    if re.search(r"(?i)\btenant\b", occupant):
        tenant.append("MLS occupant type: tenant")
    if re.search(r"(?i)\btenant", kv.get("possession", "")) or re.search(r"(?i)\btenant\s+occupied\b", kv.get("listing terms", "")):
        tenant.append("MLS: subject to a tenant")
    if parcel.get("rental") is True:
        tenant.append("public records: a registered rental")
    homestead = parcel.get("homestead") is True
    out_state = (parcel.get("out_of_state") is True or "out_of_state" in boosts) and not homestead
    absentee = (parcel.get("absentee") is True or "absentee" in boosts or out_state) and not homestead
    text_out_state = _found(_OUT_OF_STATE, text)
    text_absentee = _found(_ABSENTEE, text)
    if text_out_state:
        out_state = absentee = True
    if text_absentee:
        absentee = True
    tired_words = _found(_TIRED_LANDLORD, text)
    if tired_words:
        add("tired_landlord", f'the listing says "{tired_words[0]}"')
    elif tenant and absentee:
        add("tired_landlord", f"{tenant[0]}, and the owner lives elsewhere")
    if out_state:                                           # out of state counts on top of a tired landlord (the farthest owners)
        add("out_of_state", "public records: the owner's mailing address is out of state" if not text_out_state
            else f'the listing says "{text_out_state[0]}"')
    elif absentee and "tired_landlord" not in sig:          # an in-state absentee landlord is already the tired landlord's points
        add("absentee", "public records: an absentee owner" if not text_absentee else f'the listing says "{text_absentee[0]}"')
    # code violations
    if "code_violation_open" in boosts or "code_violation" in kinds:
        add("code_violation", "public records: an open code violation")
    if "condemned" in boosts or kinds & {"condemnation", "demolition"}:
        add("code_violation", "public records: an open condemnation / demolition order")
    for hit in _found(_CODE, text):
        add("code_violation", f'the listing says "{hit}"')
    # "as-is" / "cash only" / "investor special" wording
    for rx in (_AS_IS, _CASH_ONLY, _INVESTOR_WORDS):
        for hit in _found(rx, text):
            add("distress_wording", f'"{hit}"')
    if re.search(r"(?i)\bas[\s-]?is\b", kv.get("special listing conditions", "") + " " + kv.get("short sale", "")):
        add("distress_wording", "MLS: sold as-is")
    if re.search(r"(?i)\bfixer\b", kv.get("property condition", "")):
        add("distress_wording", "MLS condition: fixer")
    if re.fullmatch(r"(?i)\s*cash\s*", kv.get("listing terms", "") or "x"):
        add("distress_wording", "MLS terms: cash only")
    if "fixer_upper" in tags:
        add("distress_wording", "tagged fixer-upper")
    # the seller: private, company, or a blocked category
    kind = str(parcel.get("owner_kind") or "").lower()
    ownership = f"{kv.get('ownership type', '')} {kv.get('ownership', '')} {kv.get('special listing conditions', '')}"
    blocked: list[str] = []
    reason = pd_.get("block_reason")
    if reason:
        code = str(reason).strip()
        blocked.append(f"public records: {code}" if re.fullmatch(r"[a-z0-9_:\-]{1,40}", code) else "public records: a blocked seller")
    if kind in ("institutional", "ibuyer", "bank", "land_bank", "government", "receiver"):
        blocked.append(f"public records: a {kind.replace('_', ' ')} owner")
    bm = _BLOCKED_VALUE.search(ownership)
    if bm:
        blocked.append(f'MLS seller type "{" ".join(bm.group(0).lower().split())}"')
    if kind == "individual" or "estate" in sig:
        add("private_seller", "public records: a private individual owns it" if kind == "individual" else "an estate sells it")
    elif kind == "entity":
        add("entity_seller", "public records: a private company owns it (non-institutional)")
    elif not kind and re.search(r"(?i)\bprivate\b", ownership) and not bm:
        add("private_seller", "MLS: privately owned")
    years = _num(parcel.get("owner_years"))
    if "long_held" in boosts or (years is not None and years >= 10):
        add("long_held", f"owned {years:.0f}+ years" if years is not None else "owned 10+ years")
    # retail wording (only without a distress word: as-is / fixer / investor wording or an estate), no-wholesaler wording
    retail: list[str] = []
    if not (sig.get("distress_wording") or sig.get("estate")):
        for m in _RETAIL.finditer(text):
            if not (_negated(text, m) or _hypothetical(text, m)):
                retail.append(f'"{" ".join(m.group(0).lower().split())}"')
        if re.search(r"(?i)updated\s*/?\s*remodeled|updatedremodeled|\bremodeled\b", kv.get("property condition", "")):
            retail.append("MLS condition: updated / remodeled")
        if flags.get("is_new_construction") is True:
            retail.append("flagged new construction")
    no_wholesale = [f'"{h}"' for h in _found(_NO_WHOLESALE, text, negation=False)]
    units = _units(c, kv, text)
    uw = c.get("underwriting") if isinstance(c.get("underwriting"), dict) else {}
    has_area = _living_area(c, kv) is not None or uw.get("sqft_assumed") is False      # the underwriting priced a real living area
    reach = _num(uw.get("reach")) if uw else _num(c.get("reach"))
    viable = uw.get("viable") if uw else c.get("viable")
    phone = str(c.get("phone") or c.get("agent_phone") or "").strip()
    return {
        "ask": ask, "dom": dom, "dom_how": dom_how, "cuts": cuts, "signals": sig, "retail": list(dict.fromkeys(retail)),
        "no_wholesale": list(dict.fromkeys(no_wholesale)), "blocked": list(dict.fromkeys(blocked)), "units": units,
        "has_area": has_area, "reach": reach, "viable": viable if isinstance(viable, bool) else None,
        "verdict": str(c.get("email_verdict") or "").strip(), "phone": bool(phone), "zip": _zip5(c.get("zip")),
        "screened": str(c.get("source") or "") in SCREENED_SOURCES,
    }


# =============================================================================================================================
# the score
# =============================================================================================================================
def _density_points(n: int, full: float, weight: float) -> int:
    """weight x log2(1 + n) / log2(1 + full), at most weight: 1 buyer already counts, more buyers count less and less."""
    if n <= 0 or weight == 0:
        return 0
    return int(round(weight * min(1.0, math.log2(1 + n) / math.log2(1 + full))))


def _band_of(score: int, bands: dict[str, float]) -> str:
    for label in ("A", "B", "C"):
        if score >= bands[label]:
            return label
    return "D"


LOCKED_BUYER_POINTS = 15     # v7.1: a tier A / B buyer's locked box fits the house (half for a tier C box)


def score(c: dict[str, Any], *, buyer_density: dict[str, int] | None = None, policy: dict[str, Any] | None = None,
          now: datetime | None = None) -> dict[str, Any]:
    """{"score": 0-100, "boost": the same number, "tier": "A" | "B" | "C" | "D", "reasons": ["+20 price: ...", ...], "parts": {component:
    points}} for one queue item or refill candidate (see the module docstring). policy None = the active pilot policy (its `ranker:` and
    `markets:`); pass the RAW policy (engine.quant_pricing.pilot_policy()), not the refill's normalized copy, which drops both.
    buyer_density None = no buyer table (the buyers component scores 0). `now` ages the days on market; None = the stated days only."""
    pol = _policy() if policy is None else policy
    cfg = ranker_settings(pol)
    w = cfg["weights"]
    f = facts(c, now=now)
    parts: dict[str, int] = {}
    reasons: list[str] = []

    def put(code: str, points: float, text: str) -> None:
        pts = int(round(points))
        parts[code] = parts.get(code, 0) + pts
        reasons.append(f"{pts:+d} {code}: {text}")

    # price
    ask, lo, hi, top = f["ask"], cfg["price_band"]["min"], cfg["price_band"]["max"], cfg["price_partial_max"]
    if ask is None or ask <= 0:
        put("price", 0, "no ask on record")
    elif lo <= ask <= hi:
        put("price", w["price_ideal"], f"ask {_money(ask)} inside the {_money(lo)}-{_money(hi)} band a $500 / $1,000 EMD fits")
    elif hi < ask <= top:
        put("price", w["price_partial"], f"ask {_money(ask)} above the {_money(hi)} ideal band, under {_money(top)}")
    elif ask < lo:
        put("price", w["price_low"], f"ask {_money(ask)} under {_money(lo)}: land / demolition risk")
    else:
        put("price", 0, f"ask {_money(ask)} above {_money(top)}")
    # days on market
    dom = f["dom"]
    cut = f["cuts"]
    if dom is None and f["screened"] and not cut["cuts"] and not cut["bom"]:
        put("dom", w["days_partial"], "passed the import screen (45+ days on market or a price cut); neither is on the item")
    elif dom is None:
        put("dom", 0, "days on market unknown")
    elif dom >= cfg["dom_strong"]:
        put("dom", w["days_full"], f"{dom} days on market ({f['dom_how']})")
    elif dom >= cfg["dom_partial"]:
        put("dom", w["days_partial"], f"{dom} days on market ({f['dom_how']}), under {cfg['dom_strong']:g}")
    else:
        put("dom", 0, f"{dom} days on market ({f['dom_how']}), under {cfg['dom_partial']:g}")
    # price cuts and a return to the market
    cut_pts, cut_text = 0.0, []
    if cut["cuts"] >= 2 or (cut["deep"] is not None and cut["deep"] >= cfg["cut_deep_share"]):
        cut_pts, cut_text = w["price_cuts_multi"], [*cut["why"][:2], "two or more cuts / a deep cut"]
    elif cut["cuts"] == 1:
        cut_pts, cut_text = w["price_cut"], cut["why"][:2] or ["one cut"]
    if cut["bom"]:
        cut_pts += w["back_on_market"]
        cut_text.append("back on the market")
    if cut_pts:
        capped = min(cut_pts, w["cuts_cap"]) if cut_pts > 0 else cut_pts
        put("cuts", capped, "; ".join(dict.fromkeys(cut_text)) + (f" (capped at {w['cuts_cap']:g})" if capped != cut_pts else ""))
    # seller signals
    total = 0.0
    for code in ("estate", "tax_delinquent", "tired_landlord", "vacant", "code_violation", "distress_wording", "out_of_state", "absentee",
                 "private_seller", "entity_seller", "long_held"):
        found = f["signals"].get(code)
        if not found:
            continue
        pts = w[code]
        room = w["signals_cap"] - total
        if pts > 0 and room <= 0:
            reasons.append(f"+0 {code}: {'; '.join(found[:2])} (seller signals already at their cap of {w['signals_cap']:g})")
            continue
        pts = min(pts, room) if pts > 0 else pts
        total += pts
        put(code, pts, "; ".join(found[:3]))
    # verified cash buyers in the ZIP
    if buyer_density is None:
        put("buyers", 0, "no buyer-density table given")
    else:
        n = int(buyer_density.get(f["zip"], 0) or 0) if f["zip"] else 0
        if n > 0:
            put("buyers", _density_points(n, cfg["buyer_density_full"], w["buyer_density"]),
                f"{n} verified cash buyer(s) cover ZIP {f['zip']}")
        else:
            put("buyers", 0, f"no verified cash buyer covers ZIP {f['zip'] or '(none)'} (outside its market's investor ZIPs, named by no buyer)")
    # dual-exit numbers
    reach, viable = f["reach"], f["viable"]
    if reach is None:
        put("exit", 0, "no dual-exit numbers yet")
    elif reach >= cfg["reach_strong"] and viable is True:
        put("exit", w["exit_strong"], f"reach {reach:.2f} and viable (strong)")
    elif reach < cfg["reach_weak"]:
        put("exit", w["exit_weak"], f"reach {reach:.2f} under {cfg['reach_weak']:.2f} (weak)")
    else:
        put("exit", 0, f"reach {reach:.2f}{'' if viable is True else ', not viable'} (middle)")
    # contactability
    verdict = f["verdict"]
    if verdict == SAFE:
        put("contact", w["contact_safe"], "a SAFE_TO_EMAIL address")
    elif verdict == CATCH_ALL and f["phone"]:
        put("contact", w["contact_sms"], "SMS only (a catch-all address and a phone)")
    else:
        put("contact", 0, f"no address we may e-mail ({verdict.lower() or 'not verified'})")
    # market tier: the weight tier<N>_market for a tier N market, 0 when none is set (a new tier never breaks the score)
    key, tier = market_of(c, pol)
    if tier is not None:
        put("market", w.get(f"tier{tier}_market", 0), f"a Tier-{tier} market ({key})")
    # v7.1 reverse wholesaling: a buyer's LOCKED buy box already fits this house (engine/reverse_wholesale)
    if LOCKED_BUYER_POINTS:
        try:
            from engine import reverse_wholesale
            matched = reverse_wholesale.match(c, now or datetime.now(timezone.utc), locked=reverse_wholesale.locked_cached())
        except Exception:                                       # noqa: BLE001 - never breaks the score
            matched = []
        if matched:
            strong = [m for m in matched if m["tier"] in reverse_wholesale.LINED_UP_TIERS]
            put("locked_buyer", LOCKED_BUYER_POINTS if strong else LOCKED_BUYER_POINTS // 2,
                f"{len(matched)} locked buy box(es) fit it ({len(strong)} tier A / B)")
    # penalties
    if f["retail"]:
        put("retail", w["retail"], "retail wording with no distress word: " + "; ".join(f["retail"][:3]))
    if f["units"] is not None and 2 <= f["units"] <= 4 and not f["has_area"]:
        put("multi_no_sqft", w["multi_no_sqft"], f"{f['units']} units and no living area on record (the comps can't price it)")
    if f["no_wholesale"]:
        put("no_wholesale", w["no_wholesale"], "the listing says " + "; ".join(f["no_wholesale"][:2]))
    if f["blocked"]:
        put("blocked", w["blocked"], "; ".join(f["blocked"][:2]) + " (the sender holds these)")
    raw = sum(parts.values())
    final = int(max(0, min(100, raw)))
    if final != raw:
        reasons.append(f"= {final} (the sum {raw} is held to 0-100)")
    return {"score": final, "boost": final, "tier": _band_of(final, cfg["bands"]), "reasons": reasons[:MAX_REASONS], "parts": parts}


# =============================================================================================================================
# buyer density
# =============================================================================================================================
_FUNDER = re.compile(r"(?i)\bfunder\b|\bfunding\b|\blender\b|\bhard[\s-]*money\b|\btitle\b|\battorney\b|\blaw\s+firm\b")
_BUYER_ROLE = re.compile(r"(?i)cash\s*buyer|buyer|investor|flip|wholesal|jv|rehab|landlord|operator")
_ZIP_TOKEN = re.compile(r"(?<![\d$#.,])(\d{5})(?![\d]|\s*(?:\+|k\b|sq\b|sf\b|sqft\b))")
_ENTITY_TAIL = re.compile(r"(?i)\b(?:llc|l\.l\.c|inc|incorporated|corp|corporation|co|company|lp|llp|ltd|group|holdings?)\b\.?")


def _norm_name(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", _ENTITY_TAIL.sub(" ", str(text or "").lower()))


_GENERIC_NAMES = frozenset({"owner", "buyer", "investor", "investors", "cashbuyer", "unknown", "none", "test"})


def _buyer_keys(row: dict[str, Any]) -> list[str]:
    """Identity keys a buyer may be known by in any of the sources: its e-mail, its phone, its company / entity name (5+ letters), or a
    registry name of 8+ letters (a short first name alone never merges two buyers)."""
    keys: list[str] = []
    for k in ("email", "to"):
        e = str(row.get(k) or "").strip().lower()
        if "@" in e:
            keys.append(f"e:{e}")
    digits = re.sub(r"\D", "", str(row.get("phone") or ""))[-10:]
    if len(digits) == 10:
        keys.append(f"p:{digits}")
    for k, least in (("entity", 5), ("company", 5), ("name", 8)):
        n = _norm_name(row.get(k))
        if len(n) >= least and n not in _GENERIC_NAMES:
            keys.append(f"n:{n}")
    return list(dict.fromkeys(keys))


def _zip_prefixes(markets: dict[str, dict[str, Any]]) -> set[str]:
    return {z[:3] for m in markets.values() for z in m["zips"]}


def _zips_in_text(text: Any, prefixes: set[str]) -> list[str]:
    out = []
    for m in _ZIP_TOKEN.finditer(str(text or "")):
        z = m.group(1)
        if (not prefixes or z[:3] in prefixes) and z not in out:
            out.append(z)
    return out


def _covered_zips(row: dict[str, Any], markets: dict[str, dict[str, Any]], prefixes: set[str]) -> list[str]:
    """The ZIPs a buyer row covers: its own `zips` list, else the ZIPs its buy box names, else every ZIP of its market."""
    listed = row.get("zips")
    if isinstance(listed, str):                             # "43205, 43207" typed as one string
        listed = re.findall(r"\b\d{5}\b", listed)
    own = [z for z in (_zip5(x) for x in (listed if isinstance(listed, (list, tuple)) else [])) if z]
    if own:
        return list(dict.fromkeys(own))
    named = _zips_in_text(row.get("box") or row.get("buy_box") or "", prefixes)
    if named:
        return named
    key = _market_key(row.get("market") or row.get("hub") or "")
    m = markets.get(key) or next((v for v in markets.values() if v["label"] == key), None)
    return list(m["zips"]) if m else []


def _is_buyer(row: dict[str, Any], source: str) -> bool:
    if row.get("do_not_contact") or row.get("dead_reason") or str(row.get("status") or "").lower() == "dead":
        return False
    if source == "partner":
        kind = str(row.get("kind") or "").lower()
        if kind in ("transactional_funder", "funder", "lender", "title", "attorney"):
            return False
    role = f"{row.get('role') or ''} {row.get('kind') or ''}"
    if _FUNDER.search(role) and not _BUYER_ROLE.search(_FUNDER.sub(" ", role)):
        return False
    if source == "registry":
        email = str(row.get("email") or "").strip()
        phone = re.sub(r"\D", "", str(row.get("phone") or ""))
        return bool(email or len(phone) >= 10)
    return True


def load_registry(path: Path | None = None) -> tuple[list[dict[str, Any]], str]:
    """The buyer registry's rows (state/verified_buyers.json; env CEO_STATE_DIR moves the folder) and "ok" / "missing" / "unreadable".
    Read only: nothing here writes it."""
    p = path or Path(os.environ.get("CEO_STATE_DIR") or ROOT / "state") / REGISTRY_NAME
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [], "missing"
    except (OSError, ValueError):
        return [], "unreadable"
    rows = raw if isinstance(raw, list) else raw.get("buyers") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        return [], "unreadable"
    return [r for r in rows if isinstance(r, dict)], "ok"


def _load_partner_items() -> list[dict[str, Any]]:
    na = _na()
    doc = na.partner_file(na.PARTNER_QUEUE_PATH)
    return [i for i in doc.get("items") or [] if isinstance(i, dict)]


def buyer_density_by_zip(*, registry: list[dict[str, Any]] | None = None, partner_items: list[dict[str, Any]] | None = None,
                         extra: list[dict[str, Any]] | None = None, policy: dict[str, Any] | None = None) -> dict[str, int]:
    """{ZIP: distinct verified cash buyers covering it}. registry None = state/verified_buyers.json; partner_items None = the sender's
    partner queue; extra = engine.buyer_sourcing.discover_repeat_buyers rows (entities with their ZIPs). A buyer known in two sources
    (the same e-mail, phone or name) counts once. Funders, title companies, attorneys, dead and do-not-contact rows never count; a
    registry row needs an e-mail or a phone. A row covers the ZIPs it lists, else the ZIPs its buy box names, else its market's ZIPs."""
    pol = _policy() if policy is None else policy
    markets = _policy_markets(pol)
    prefixes = _zip_prefixes(markets)
    if registry is None:
        registry = load_registry()[0]
    if partner_items is None:
        try:
            partner_items = _load_partner_items()
        except Exception:                                   # noqa: BLE001 - an unreadable partner file only drops its buyers from the count
            partner_items = []
    parent: dict[int, int] = {}

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    owners: dict[str, int] = {}
    rows: list[tuple[int, list[str]]] = []
    for source, batch in (("registry", registry), ("partner", partner_items), ("extra", extra or [])):
        for row in batch or []:
            if not isinstance(row, dict) or not _is_buyer(row, source):
                continue
            zips = _covered_zips(row, markets, prefixes)
            if not zips:
                continue
            idx = len(rows)
            parent[idx] = idx
            for key in _buyer_keys(row) or [f"row:{source}:{idx}"]:
                if key in owners:
                    a, b = find(owners[key]), find(idx)
                    if a != b:
                        parent[b] = a
                else:
                    owners[key] = idx
            rows.append((idx, zips))
    per_zip: dict[str, set[int]] = {}
    for idx, zips in rows:
        root = find(idx)
        for z in zips:
            per_zip.setdefault(z, set()).add(root)
    return {z: len(ids) for z, ids in sorted(per_zip.items())}


# =============================================================================================================================
# the queue
# =============================================================================================================================
def _na() -> Any:
    """The national sender's module (its queue lock, reader and atomic writer), loaded the way engine/free_lead_sourcing.py does."""
    from core.script_loader import load                         # thread-safe (v5.6)
    return load("national_autopilot")


def _sent_item_ids(na: Any) -> set[str]:
    """Ids of queue items the sender has a send record for (sent, sending, unconfirmed or bounced): those are never re-scored."""
    st = na.load_state()
    out: set[str] = set()
    for rec in st.get("sends") or []:
        status = str(rec.get("status") or "")
        if rec.get("item") and (status in SENT_STATUSES or status.startswith("bounced")):
            out.add(str(rec["item"]))
    return out


def rerank_queue(now: datetime, *, dry: bool = False, sources: tuple[str, ...] = DEFAULT_SOURCES,
                 policy: dict[str, Any] | None = None, extra_buyers: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Re-score every unsent deal of `sources` in the sender's queue and set ONLY its boost, close_score and close_reasons.

    Under the sender's `queue` lock (the daemon, --hold / --release, the sniper and queue_ops take the same one) the queue file is re-read,
    changed in memory and written atomically (scripts/national_autopilot.atomic_write_json) only when something changed; hold, skip, held,
    id, body and every other field are never touched, and items of other sources, items with a send record and dead items are left as
    they are. dry=True computes the same counts and writes nothing. Returns counts only (no street, name, address or price)."""
    na = _na()
    pol = _policy() if policy is None else policy
    registry, registry_status = load_registry()
    counts: Counter[str] = Counter()
    tiers: Counter[str] = Counter()
    parts_seen: Counter[str] = Counter()
    scores: list[int] = []
    written = False
    with na.file_lock("queue"):
        doc = na.read_json(na.QUEUE_PATH, {}) or {}
        items = doc.get("items") if isinstance(doc, dict) else None
        if not isinstance(items, list):
            items = []
        try:
            partners = _load_partner_items()
            partner_status = "ok"
        except Exception:                                   # noqa: BLE001 - counted, never fatal: the partners only add buyer density
            partners, partner_status = [], "unreadable"
        density = buyer_density_by_zip(registry=registry, partner_items=partners, extra=extra_buyers, policy=pol)
        sent = _sent_item_ids(na)
        for it in items:
            counts["items"] += 1
            if not isinstance(it, dict):
                counts["skipped_not_an_item"] += 1
                continue
            if str(it.get("source") or "") not in sources:
                counts["skipped_other_source"] += 1
                continue
            if str(it.get("id") or "") in sent:
                counts["skipped_sent"] += 1
                continue
            if str(it.get("status") or "").lower() in DONE_ITEM_STATUSES:
                counts["skipped_done"] += 1
                continue
            res = score(it, buyer_density=density, policy=pol, now=now)
            counts["scored"] += 1
            tiers[res["tier"]] += 1
            scores.append(res["score"])
            parts_seen.update(k for k, v in res["parts"].items() if v)
            new = {"boost": res["boost"], "close_score": res["score"], "close_reasons": res["reasons"]}
            if all(it.get(k) == v for k, v in new.items()):
                counts["unchanged"] += 1
                continue
            counts["changed"] += 1
            if not dry:
                it.update(new)
        if counts["changed"] and not dry:
            na.atomic_write_json(na.QUEUE_PATH, doc)
            written = True
    return {
        "dry": dry, "written": written, "sources": list(sources),
        **{k: counts.get(k, 0) for k in ("items", "scored", "changed", "unchanged", "skipped_other_source", "skipped_sent", "skipped_done",
                                          "skipped_not_an_item")},
        "tiers": {t: tiers.get(t, 0) for t in ("A", "B", "C", "D")},
        "score_max": max(scores) if scores else None, "score_median": statistics.median(scores) if scores else None,
        "score_min": min(scores) if scores else None, "parts_nonzero": dict(sorted(parts_seen.items())),
        "buyer_zips": len(density), "registry": registry_status, "partners": partner_status,
        "ranker_problems": len(_settings_and_problems(pol)[1]),
    }
