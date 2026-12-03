"""The clone score (2026-11-14, the operator's CEO directive): which listings look like the deals that actually said
yes (offers accepted at roughly 88-89% of the ask on tenant-occupied 2-families, and a 2-family whose agent took our number to
the seller and asked for proof of funds), so the daily cold e-mail goes to them first and to nothing that can't sign.

The price never changes here: the offer is still the desk's one firm number (`offer_math`, buyer max - $10K, never
above 90% of the ask). This only reads where that number lands and what the house is:

- the corridor: our offer (buyer max - the target fee) at 75-94% of the ask (operator 2026-11-14); under it a cold
  opener is a lowball the seller won't answer (72% only on a day with fewer than 15 corridor candidates); above it
  our comps are probably off; asks only between $180K and $900K (what local flippers fund);
- the house: 2-4 units, tenants (retail buyers can't get an owner-occupant loan with a lease in place), estate /
  probate words, a listed foreclosure, 75+ / 120+ days on the market, a price cut, fixer words, a town where investors
  buy (`clone.investor_towns`), the living area on record (a firm number can go out on the first reply);
- out: retail / renovated listings, off-market listings, no valuation or no ask.

Every score carries its parts (`CloneScore.parts`), like every other score in the engine.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.config import settings
from db.models import DistressSignal, Lead, Property, SignalType, Valuation
from engine.deal_priority import priority as deal_priority  # noqa: F401 - live conversations: close probability x spread / days

TENANTS = re.compile(r"(?i)\b(tenants?|tenant[- ]occupied|occupied|leases?d?|rented|income[- ]producing|rent roll|"
                     r"month[- ]to[- ]month|section 8|cash flow)\b")
ESTATE = re.compile(r"(?i)\b(estate sale|estate|probate|executor|heirs?|court[- ]ordered)\b(?! agent)")
DEFAULT_TOWNS = ("Asbury Park", "Neptune", "Neptune City", "Long Branch", "Keansburg", "New Brunswick", "Edison",
                 "Plainfield", "Rahway", "Linden", "Elizabeth", "Garfield", "Paterson", "Passaic", "Irvington",
                 "Newark", "East Orange", "Orange", "Jersey City", "Bayonne", "Perth Amboy", "Trenton", "Union",
                 "Hillside", "Roselle", "Woodbridge", "Carteret", "Sayreville")


def cfg() -> dict[str, Any]:
    return dict(settings().get("clone") or {})


@dataclass
class CloneScore:
    lead_id: int
    score: float
    ratio: float | None                 # our offer (buyer max - target fee) / the ask
    eligible: bool                      # may get a cold opener
    why_not: str = ""
    parts: dict[str, float] = field(default_factory=dict)
    facts: dict[str, Any] = field(default_factory=dict)
    tier: int = 0                       # 1-3 when `clone.tiers` is on (operator 2026-11-14 scale-up), else 0


def offer_ratio(v: Valuation | None, ask: float | None) -> float | None:
    """The desk's offer before the 90%-of-ask cap, as a share of the ask (buyer max - the target fee)."""
    from engine.offer_math import fees
    if v is None or not ask:
        return None
    q = (v.assumptions_json or {}).get("quant") or {}
    bmax = q.get("buyer_max")
    if bmax:
        return round((float(bmax) - fees()[0]) / float(ask), 3)
    return round(float(v.mao_aggressive) / float(ask), 3) if v.mao_aggressive else None


def _town(p: Property) -> str:
    return (p.city or re.sub(r"(?i)\s+(city|twp|township|boro|borough|town)$", "", p.municipality or "")).strip().title()


# red flags that cost an investor the deal (not the repair items a fixer buyer wants: oil tank, mold, structure)
AI_PENALTIES = {"leased_solar": 8.0, "rent_control_locked": 8.0, "uncooperative_tenant": 5.0, "hoa_restrictions": 5.0}


def _insight(session: Session, lead: Lead) -> Any:
    if not (settings().get("ai_batch") or {}).get("use_insights", True):
        return None
    try:
        from engine.ai_jobs import insight_for
        return insight_for(session, lead)
    except Exception:                                      # noqa: BLE001 - no insight: the plain score
        return None


def score(session: Session, lead: Lead, *, floor: float | None = None) -> CloneScore:
    from engine import listing_facts
    from engine import offer_math as om
    from engine.fast_track import is_listed_foreclosure
    from engine.scoring import listing_off_market
    from engine.underwriter import asking_price
    c = cfg()
    p = lead.property
    v = p.current_valuation if p is not None else None
    lst = om.listing_for(session, lead) if p is not None else None
    ask = (asking_price(p) if p is not None else None) or (float(lst.list_price) if lst is not None and lst.list_price
                                                          else None)
    r = offer_ratio(v, ask)
    out = CloneScore(lead_id=lead.id, score=0.0, ratio=r, eligible=False)
    if p is None or v is None or not ask:
        out.why_not = "no valuation or no asking price"
        return out
    text = om.listing_text(session, lead) or ""
    cond = om.condition(session, lead)
    ins = _insight(session, lead)
    if ins is not None and cond == "unknown":
        # the listing's words read by Claude once (engine/ai_batch.py job A) settle a condition the keywords missed
        cond = {"turnkey": "retail", "medium_rehab": "fixer", "heavy_gut": "fixer",
                "structural_teardown": "fixer"}.get(str(ins.rehab_scope or ""), cond)
    facts_parsed = listing_facts.parsed(lst) if lst is not None else {}
    # the listing's own "2-family" / "triplex" counts too (engine/listing_facts.py); the property record isn't changed
    units = max(int(p.dwellings or 1), int(facts_parsed.get("units") or 1))
    rents = facts_parsed.get("rent_total")
    dom = int(lst.days_on_market) if lst is not None and lst.days_on_market is not None else None
    cut = bool(lst is not None and lst.price_reduced)
    towns = {t.lower() for t in (c.get("investor_towns") or DEFAULT_TOWNS)}
    w = {"corridor": 30, "high": 35, "near": 12, "multi": 15, "big": 5, "tenants": 10, "estate": 10,
         "foreclosure": 10, "dom120": 12, "dom75": 8, "cut": 8, "fixer": 10, "town": 8, "sqft": 4,
         **dict(c.get("weights") or {})}
    lo, hi = (float(x) for x in (c.get("corridor") or [0.75, 0.94]))
    parts: dict[str, float] = {}
    if r is not None:
        if r > hi:
            # our number at or above the ask usually means the comps are off (2026-11-14 audit: the 90%+ band had 3
            # houses and 0 replies); the desk checks before stating a number, so it ranks like "just under"
            parts[f"offer at {r:.0%} of ask (check the comps)"] = w["near"]
        elif r >= lo:
            parts[f"offer at {r:.0%} of ask (corridor)"] = w["corridor"] + 5 * (r - lo) / max(hi - lo, 0.01)
        elif r >= lo - 0.06:
            parts[f"offer at {r:.0%} of ask (just under)"] = w["near"]
    if 2 <= units <= 4:
        parts[f"{units} units"] = w["multi"]
    elif units >= 5:
        parts[f"{units} units"] = w["big"]
    if TENANTS.search(text) or rents:
        parts["tenants / rents"] = w["tenants"]
    if ESTATE.search(text) or p.is_estate_owned:
        parts["estate / probate"] = w["estate"]
    if is_listed_foreclosure(p):
        parts["listed foreclosure"] = w["foreclosure"]
    if dom is not None and dom >= 120:
        parts[f"{dom} days on market"] = w["dom120"]
    elif dom is not None and dom >= 75:
        parts[f"{dom} days on market"] = w["dom75"]
    if cut:
        parts["price cut"] = w["cut"]
    if cond == "fixer":
        parts["fixer words"] = w["fixer"]
    if _town(p).lower() in towns:
        parts[f"investor town ({_town(p)})"] = w["town"]
    if (v.assumptions_json or {}).get("sqft_source") == "record":
        parts["living area on record"] = w["sqft"]
    if ins is not None:
        m = int(ins.ai_motivation_score or 0)
        if m > 50:
            parts[f"seller motivation {m}/100 (AI read)"] = round(float(w.get("ai_motivation", 10)) * (m - 50) / 50, 1)
        for flag, pts in AI_PENALTIES.items():
            if flag in (ins.red_flags_json or []):
                parts[f"{flag.replace('_', ' ')} (AI read)"] = -float(w.get(f"ai_{flag}", pts))
    out.parts = {k: round(float(x), 1) for k, x in parts.items()}
    out.score = round(sum(out.parts.values()), 1)
    from core.states import property_state
    out.facts = {"street": (p.street_address or "").title(), "town": _town(p), "county": (p.county or "").title(),
                 "state": property_state(p),
                 "units": units, "ask": ask, "dom": dom, "cut": cut, "condition": cond, "rent_total": rents,
                 "offer": round(r * ask, -2) if r else None}
    from core.states import cold_hold
    held = cold_hold(p)
    if held:                                       # operator 2026-11-15: Philadelphia 191xx gets no cold opener
        out.why_not = held
        return out
    floor = float(floor if floor is not None else c.get("min_offer_ratio", lo))
    top = float(c.get("max_offer_ratio", hi))
    lo_ask, hi_ask = float(c.get("min_ask", 0) or 0), float(c.get("max_ask", 0) or 0)
    if c.get("tiers"):
        return _tiered(out, c, session, lead, p, v, ask=ask, r=r, cond=cond, text=text, units=units, rents=rents,
                       dom=dom, cut=cut, towns=towns, top=top, lo_ask=lo_ask, hi_ask=hi_ask)
    if cond == "retail":
        out.why_not = "retail / renovated listing"
    elif listing_off_market(p):
        out.why_not = "off the market"
    elif (lo_ask and ask < lo_ask) or (hi_ask and ask > hi_ask):
        out.why_not = f"asking {ask:,.0f} is outside ${lo_ask / 1000:.0f}K-${hi_ask / 1000:.0f}K"
    elif r is None or r < floor:
        out.why_not = f"our offer would be {r:.0%} of the ask (under {floor:.0%})" if r else "no offer number"
    elif r > top:
        out.why_not = f"our numbers are {r:.0%} of the ask: check the comps before any opener"
    else:
        out.eligible = True
    return out


# -- the three tiers (operator 2026-11-14: "fill all 80 daily opener slots in strict priority tiers") ---------------
AS_IS = re.compile(r"(?i)\b(as[- ]is|cash only|cash buyers? only|cash or 203k|investor special|handyman)\b")
DEFAULT_TIER3_COUNTIES = ("Monmouth", "Middlesex", "Union", "Essex", "Passaic", "Hudson", "Somerset", "Mercer")


def _tiered(out: CloneScore, c: dict[str, Any], session: Session, lead: Lead, p: Property, v: Valuation, *, ask: float,
            r: float | None, cond: str, text: str, units: int, rents: Any, dom: int | None, cut: bool, towns: set[str],
            top: float, lo_ask: float, hi_ask: float) -> CloneScore:
    """Tier 1: our offer at 78-94% of the ask on a 2-4 family, a fixer, a listed foreclosure or 60+ days on the market.
    Tier 2: 72-78% with a motivation sign (price cut, tenants / rents, estate, "as-is" / "cash only", fixer words, 75+
    days), and any other 75-94% listing (it was a corridor deal before the tiers; supply never shrinks).
    Tier 3: a fixer / estate / 2-4 family / listed foreclosure in a top county or investor town whose number still
    needs the living area (the opener asks "still available?" and the seller's net comes before any price), our offer at
    65%+ of the ask when we have one. Never retail, off the market, outside $180K-$900K, or above 94% (comps check)."""
    from engine.fast_track import is_listed_foreclosure
    from engine.scoring import listing_off_market
    t1_lo, t2_lo, t3_lo = (float(x) for x in (c.get("tier_floors") or [0.78, 0.72, 0.65]))
    corridor_lo = float(c.get("min_offer_ratio", 0.75))
    multi = 2 <= units <= 4
    foreclosure = is_listed_foreclosure(p)
    fixer = cond == "fixer"
    estate = bool(ESTATE.search(text) or p.is_estate_owned)
    motivated = bool(cut or TENANTS.search(text) or rents or estate or AS_IS.search(text) or fixer
                     or (dom is not None and dom >= 75))
    no_area = not (p.sqft or (v.assumptions_json or {}).get("sqft_source") in ("record", "agent", "listing_text"))
    counties = {x.lower() for x in (c.get("tier3_counties") or DEFAULT_TIER3_COUNTIES)}
    where = (p.county or "").strip().lower().removesuffix(" county") in counties or _town(p).lower() in towns
    if cond == "retail":
        out.why_not = "retail / renovated listing"
    elif listing_off_market(p):
        out.why_not = "off the market"
    elif (lo_ask and ask < lo_ask) or (hi_ask and ask > hi_ask):
        out.why_not = f"asking {ask:,.0f} is outside ${lo_ask / 1000:.0f}K-${hi_ask / 1000:.0f}K"
    elif r is not None and r > top:
        out.why_not = f"our numbers are {r:.0%} of the ask: check the comps before any opener"
    elif r is not None and r >= t1_lo and (multi or fixer or foreclosure or (dom is not None and dom >= 60)):
        out.tier = 1
    elif r is not None and ((t2_lo <= r < t1_lo and motivated) or r >= corridor_lo):
        out.tier = 2
    elif (fixer or estate or multi or foreclosure) and where and no_area and (r is None or r >= t3_lo):
        out.tier = 3
    else:
        out.why_not = (f"our offer would be {r:.0%} of the ask (no tier)" if r is not None else "no offer number")
    out.eligible = out.tier > 0
    if out.tier:
        out.parts[f"tier {out.tier}"] = 0.0
        # global ranking across NJ / PA / NY (2026-11-15): the end buyer's profit spread joins the clone score, so a
        # deal with more room for the flipper (and so for us) ranks first inside its tier
        sw = float(c.get("spread_weight", 0) or 0)
        q = (v.assumptions_json or {}).get("quant") or {}
        profit = float(((q.get("buyer") or {}).get("profit")) or 0)
        from engine import quant_pricing as qp
        floor_p = float(qp.costs()["end_buyer"]["min_profit"])
        if sw and profit > floor_p:
            pts = round(min((profit - floor_p) / 10000 * sw, float(c.get("spread_max", 8))), 1)
            if pts >= 0.5:
                out.parts[f"flipper profit ${profit / 1000:,.0f}K"] = pts
                out.score = round(out.score + pts, 1)
    return out


def tier_counts(session: Session) -> dict[str, int]:
    """How many listed leads qualify in each tier, and how many of them we've never e-mailed (counts only), plus the
    Tier 1-2 count per state (tri-state expansion: `t12_nj` / `t12_pa` / `t12_ny`)."""
    counts = {"tier1": 0, "tier2": 0, "tier3": 0, "tier1_new": 0, "tier2_new": 0, "tier3_new": 0,
              "t12_nj": 0, "t12_pa": 0, "t12_ny": 0}
    for lead in listed_leads(session):
        try:
            s = score(session, lead)
        except Exception:                                   # noqa: BLE001 - an odd record is skipped
            continue
        if s.tier:
            counts[f"tier{s.tier}"] += 1
            if not lead.last_contact_at:
                counts[f"tier{s.tier}_new"] += 1
            if s.tier <= 2:
                key = f"t12_{str(s.facts.get('state') or 'NJ').lower()}"
                counts[key] = counts.get(key, 0) + 1
    return counts


def eligible(session: Session, leads: list[Lead]) -> list[CloneScore]:
    """Clone deals among `leads`, best first: the 75-94% corridor, plus 72-75% only on a day with fewer than
    `fallback_when` corridor candidates (those rank after every corridor deal). With `clone.tiers`: Tier 1, then 2,
    then 3, best score first inside each."""
    c = cfg()
    if c.get("tiers"):
        scored = []
        for lead in leads:
            try:
                s = score(session, lead)
            except Exception:                               # noqa: BLE001 - an odd record is skipped, never sent
                continue
            if s.eligible:
                scored.append(s)
        ranked = sorted(scored, key=lambda s: (s.tier, -s.score, -(s.ratio or 0), s.lead_id))
        return diversify(ranked, c, {ld.id: _agent_key(ld) for ld in leads})
    fb = float(c.get("fallback_ratio", c.get("min_offer_ratio", 0.75)))
    main_floor = float(c.get("min_offer_ratio", 0.75))
    main, spare = [], []
    for lead in leads:
        try:
            s = score(session, lead, floor=min(fb, main_floor))
        except Exception:                                   # noqa: BLE001 - an odd record is skipped, never sent
            continue
        if not s.eligible:
            continue
        (main if (s.ratio or 0) >= main_floor else spare).append(s)
    main.sort(key=lambda s: (-s.score, -(s.ratio or 0), s.lead_id))
    spare.sort(key=lambda s: (-s.score, -(s.ratio or 0), s.lead_id))
    return main + (spare if len(main) < int(c.get("fallback_when", 15)) else [])


def _agent_key(lead: Lead) -> str | None:
    from db.models import ContactType
    for c in lead.contacts:
        if c.contact_type == ContactType.LISTING_AGENT and (c.email or c.name):
            return (c.email or c.name or "").strip().lower()
    return None


def diversify(ranked: list[CloneScore], c: dict[str, Any] | None = None,
              agent_of: dict[int, str | None] | None = None) -> list[CloneScore]:
    """The diversity cap on the global ranking (2026-11-15 tri-state): inside the first `cap_slots` (the day's openers)
    no county takes more than `county_cap_share` of them and no listing agent more than `agent_cap` listings; the
    rest keep their order after the head (used only when nothing else is left). Off when `cap_slots` is 0."""
    import math
    from collections import Counter
    c = c if c is not None else cfg()
    slots = int(c.get("cap_slots", 0) or 0)
    if not slots:
        return ranked
    cap_c = max(1, math.ceil(float(c.get("county_cap_share", 1.0)) * slots))
    cap_a = int(c.get("agent_cap", 0) or 0)
    agent_of = agent_of or {}
    head: list[CloneScore] = []
    rest: list[CloneScore] = []
    per_c: Counter[tuple[str, str]] = Counter()
    per_a: Counter[str] = Counter()
    for s in ranked:
        where = (str(s.facts.get("state") or "NJ"), str(s.facts.get("county") or "").lower())
        agent = agent_of.get(s.lead_id)
        if len(head) < slots and per_c[where] < cap_c and not (cap_a and agent and per_a[agent] >= cap_a):
            head.append(s)
            per_c[where] += 1
            if agent:
                per_a[agent] += 1
        else:
            rest.append(s)
    return head + rest


def listed_leads(session: Session) -> list[Lead]:
    stmt = (select(Lead).join(Property, Lead.property_id == Property.id)
            .join(DistressSignal, (DistressSignal.property_id == Property.id)
                  & DistressSignal.signal_type.in_((SignalType.STALE_LISTING, SignalType.ACTIVE_LISTING))
                  & DistressSignal.active.is_(True))
            .join(Valuation, (Valuation.property_id == Property.id) & Valuation.is_current.is_(True))
            .where(Lead.status_stage.notin_(["DEAD", "DO_NOT_CONTACT", "CLOSED"])))
    return list(dict.fromkeys(session.scalars(stmt)))


def rank(session: Session, limit: int = 15, *, uncontacted_only: bool = True) -> list[CloneScore]:
    """The best clone deals, eligible ones only, highest score first (never e-mailed yet, by default)."""
    leads = [ld for ld in listed_leads(session) if not (uncontacted_only and ld.last_contact_at)]
    return eligible(session, leads)[:limit]
