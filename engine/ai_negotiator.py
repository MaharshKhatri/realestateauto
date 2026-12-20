"""Grounded negotiations and durable autonomous replies across the fleet."""
from __future__ import annotations

import contextlib
import hashlib
import imaplib
import json
import math
import os
import random
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from engine import conversation, listing_media
from engine import anthropic_client as ac, deal_ledger, deal_signals, media_analyzer, seller_net, zero_reask
from engine import auto_negotiator as an
from engine import negotiator_spec as spec
from engine import push_notify
from engine import telemetry as tm

ROOT = Path(__file__).resolve().parents[1]

# -- constants (spec section 1; the operator's ladder formulas) -----------------------------------------------------------------------------
LLM_MODEL = ac.SONNET
LLM_MODES = an.LLM_MODES
LLM_MODE_DEFAULT = an.LLM_MODE_DEFAULT
PRICED_AUTO_STATES = frozenset({"MI", "OH", "IN", "TN", "AL", "WI"})     # states where non-binding priced offers/counters run autonomously in priced_live
PRICE_FREE_AUTO_STATES = frozenset({"TX", "MS", "NC", "AZ", "ND", "GA", "NV"})  # inquiry-only / price-free autonomous states; all other legal states allowed via auto_decision
CLEARANCE_STATES = frozenset({"FL", "KS"})
OPEN_GAP, CEIL_GAP, ROUND_TO = 15_000, 8_000, 500
BUYER_MAX_ARV_RATIO = 0.70
LOWBALL_FLOOR = 0.50                                                  # an opening below 50% of the ask is never stated: ask the seller's net first
CREATIVE_NOVATION_PIVOT_V78 = True                                    # v7.8: offer seller-financing / subject-to / novation pivot once before passing
WALKTHROUGH_NO_GHOST_V78 = True                                       # v7.8: never ghost walkthrough agents on email/SMS even if marked dead
MAX_OPEN_TO_ASK = 0.90                                                # an opening never above 90% of the ask; nothing ever above the ask
MAX_NUMBERS_PER_THREAD = 2                                            # the opening, then best and final
MIN_COMPS = 3
SELLER_COST_PCT = {"default": 0.07, "TX": 0.065, "IN": 0.065, "OH": 0.069, "MI": 0.0786, "WI": 0.068, "TN": 0.0687}   # commission + closing + transfer tax; net -> price
MIN_CONFIDENCE = 0.70
NON_BINDING_CONFIDENCE = 0.55
CALIBRATED_V3_V80 = True
MAX_AUTO_TURNS_PER_THREAD = 4
MIN_HOURS_BETWEEN_AUTO_SENDS = 4
DELAY_MINUTES = (0.0, 0.5)                                            # v5.0 near-instant replies sent on next 2-minute cycle
LIVE_SESSION_MODE = True                                              # v7.6: 60-120s turnaround when counterparty replies inside 15m
INVITED_OFFER_ROUTE = True                                            # v7.6: generate/route comp-backed offer when agent invites offer
LIVE_SESSION_DELAY_SECONDS = (60.0, 90.0)
_RETAIL_TURNKEY = re.compile(r"(?i)\b(?:move[- ]?in ready|turn[- ]?key|fully renovated|completely remodeled|newly renovated|retail ready)\b")
_BUYER_POF_ASK = re.compile(r"(?i)\b(?:send|share|provide|need|before (?:i|we) send|require).{0,40}\b(?:proof of funds|pof|bank statement)\b")
EFFORT = "medium"
MAX_TOKENS = 3000
LEAN_DECISION_TOKENS = 1200                                           # v6.4 lean: the decision JSON (read + decision + reply + self-check), not a bare 400-token reply
SYSTEM_TTL = "1h"
STRICT_DIGITS = False        # False: digit groups of 3+ other than the house number are refused (a 5-minute video is fine). True: ANY digit other than the house number is refused (the spec's literal reading)
EXPOSE_NUMBERS_TO_MODEL = False   # False: the model sees flags and gap classes, never the buyer maximum, opening, ceiling, ARV or rehab (they are filled in by code). True = the spec's DEAL_FACTS verbatim
HISTORY_MESSAGES = 8
HISTORY_CHARS = 1500
MEMORY_CHARS = 5400
DIGEST_AT = (18, 45)                                                  # the evening executive digest, ET
BACKUP_DAYS = 7
BACKUP_AT = (10, 30)
FACTS_VERSION = "neg-facts-1"
NON_BINDING = "This is a non-binding as-is offer subject to a written purchase agreement, inspection, and review."
DISCLOSURE = "subject to a written purchase agreement, inspection, and review"
TRANSPORT: Any = None                                                 # tests (and nothing else) install a fake HTTPS transport here

PRICED_ACTIONS = frozenset({"SEND_OPENING", "SEND_BEST_AND_FINAL", "RESTATE_LAST_NUMBER"})
REPLY_ACTIONS = frozenset({"SEND_PRICE_FREE_REPLY", "ASK_FACTS", "ASK_SELLER_NET", "SEND_OPENING", "SEND_BEST_AND_FINAL", "RESTATE_LAST_NUMBER", "OFFER_BACKUP", "KILL_AND_PIVOT",
                           "BUYER_REPLY"})
ESCALATE_TAGS = {"ACCEPT_AND_ESCALATE": "READY-TO-SIGN", "ESCALATE_CALL_REQUIRED": "CALL-REQUIRED", "ESCALATE_THIN_DEAL": "THIN-DEAL", "ESCALATE_REVIEW": "REVIEW"}
SILENT_ACTIONS = frozenset({"WAIT_NO_REPLY", "STOP_NO_REPLY"})
GROUNDING_TERMS = ("probate", "tax sale", "foreclosure", "fire damage", "estate")
ACCESS = re.compile(r"\b(?:lock[ -]?box|combo|walk[ -]?through|showing|access code)\b", re.I)
WALK_TIME = re.compile(r"\b(?:today|tomorrow|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b[^.!?\n]{0,35}?\b(?:1[0-2]|0?[1-9])(?::[0-5]\d)?\s*(?:am|pm)\b", re.I)
LIVE_MODES = ("price_free_live", "priced_live")
ALL_ACTIONS = tuple(spec.DECISION_SCHEMA["properties"]["decision"]["properties"]["action"]["enum"])
PLACEHOLDERS = tuple(spec.DECISION_SCHEMA["properties"]["reply"]["properties"]["placeholders_used"]["items"]["enum"])
ACTION_PLACEHOLDERS = {
    "SEND_OPENING": {"{ARV_LOW}", "{ARV_HIGH}", "{REHAB}", "{COMP_1}", "{COMP_2}", "{COMP_3}", "{CLOSE_DAYS}"},          # {OPENING} / {CEILING} have their own rules in v5_placeholders
    "SEND_BEST_AND_FINAL": {"{ARV_LOW}", "{ARV_HIGH}", "{REHAB}", "{COMP_1}", "{COMP_2}", "{COMP_3}", "{CLOSE_DAYS}"},
    "RESTATE_LAST_NUMBER": {"{RESTATE_LAST}", "{CLOSE_DAYS}"},
    "OFFER_BACKUP": {"{RESTATE_LAST}", "{CLOSE_DAYS}"},
    "KILL_AND_PIVOT": {"{THEIR_NUMBER}", "{CLOSE_DAYS}"},
    "SEND_PRICE_FREE_REPLY": {"{CLOSE_DAYS}"}, "ASK_FACTS": {"{CLOSE_DAYS}"}, "ASK_SELLER_NET": {"{CLOSE_DAYS}"}, "BUYER_REPLY": set(),
}
STATE_PACKET = {
    "OH": "OH: the R.C. 5301.95 form signed and dated by both sides BEFORE the agreement.",
    "IN": "IN: the sentence 'This solicitation is not from a licensed real estate professional.' plus the legal names on every page sent.",
    "WI": "WI: the 710.13 seller notice at signing and the assignee notice at assignment.",
    "AL": "AL: the 8-42-2 notices (marketing intent before marketing; 3 business days' notice of the assignment date).",
    "TX": "TX: the Occ. Code 1101.0045 / Prop. Code 5.0205 disclosures before the contract is marketed.",
}
HOLDING_REPLY = "Thank you. I'm putting the written agreement together now and will send it shortly for the seller's review."
# The operator's funded Dec 2026 earnest-money policy, the same terms scripts/contract_packet_builder.py (earnest_money, EARNEST_DUE) writes into the PSA draft.
TERMS_TO_WRITE = ("Buyer: Maharsh Khatri and/or assigns; as-is; close 21-30 days after the inspection period or on the seller's date; $250 refundable EMD, wired to the named title company within 3 business days of the Effective Date, 100% refundable during a "
                  "10-business-day inspection contingency (full refund if Buyer cancels within it)")


def _terms_to_write(emd: dict[str, Any] | None) -> str:
    """v5.8: over the EMD cap the deposit moves to the end of the inspection period (or the assignee pays it)."""
    if emd and emd.get("deferred"):
        return TERMS_TO_WRITE.replace("wired to the named title company within 3 business days of the Effective Date",
                                      "due at the end of the 10-business-day inspection period or paid by the assignee (EMD cap)")
    return TERMS_TO_WRITE


def _na() -> Any:
    return an._na()


# -- the mini schema validator (no third-party dependency: the VM runs only the sender's packages) ------------------------------------------
def _type_ok(value: Any, t: str) -> bool:
    return {"object": isinstance(value, dict), "array": isinstance(value, list), "string": isinstance(value, str), "boolean": isinstance(value, bool),
            "number": isinstance(value, (int, float)) and not isinstance(value, bool), "integer": isinstance(value, int) and not isinstance(value, bool), "null": value is None}.get(t, False)


def schema_errors(value: Any, schema: dict[str, Any], root: dict[str, Any], path: str = "$") -> list[str]:
    """JSON-Schema subset used by DECISION_SCHEMA: type, enum, properties, required, additionalProperties, items, anyOf, $ref."""
    if "$ref" in schema:
        node: Any = root
        for part in schema["$ref"].lstrip("#/").split("/"):
            node = node[part]
        return schema_errors(value, node, root, path)
    if "anyOf" in schema:
        if any(not schema_errors(value, sub, root, path) for sub in schema["anyOf"]):
            return []
        return [f"{path}: matches none of the allowed shapes"]
    errs: list[str] = []
    t = schema.get("type")
    if t and not _type_ok(value, t):
        return [f"{path}: expected {t}"]
    if "enum" in schema and value not in schema["enum"]:
        errs.append(f"{path}: {value!r} is not an allowed value")
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        for req in schema.get("required") or []:
            if req not in value:
                errs.append(f"{path}.{req}: missing")
        if schema.get("additionalProperties") is False:
            errs += [f"{path}.{k}: not allowed" for k in value if k not in props]
        for k, sub in props.items():
            if k in value:
                errs += schema_errors(value[k], sub, root, f"{path}.{k}")
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, v in enumerate(value):
            errs += schema_errors(v, schema["items"], root, f"{path}[{i}]")
    return errs


# -- the pricing ladder (Python only) ------------------------------------------------------------------------------------------------------
def floor_to(x: float, step: int) -> int:
    return int(math.floor(round(x / step, 9)) * step)


def money(n: float | int) -> str:
    return f"${int(round(n)):,}"


def seller_cost_pct(state: str | None) -> float:
    return SELLER_COST_PCT.get((state or "").upper(), SELLER_COST_PCT["default"])


def price_equivalent(number: float, kind: str | None, state: str | None) -> int:
    """A seller NET becomes the price that nets it: net / (1 - the state's cost share). Any other number is already a price."""
    if kind == "seller_net":
        return int(round(number / (1 - seller_cost_pct(state))))
    return int(round(number))


@dataclass
class Ladder:
    numbers_allowed: bool
    why: str = ""
    buyer_max: int = 0
    opening: int = 0
    ceiling: int = 0
    lowball_guard: bool = False
    dead: bool = False
    gap: str = "none"                                                  # none | le_ceiling | between | over_buyer_max
    price_eq: int | None = None
    arv: float = 0.0
    rehab: float = 0.0
    ask: float = 0.0


def _num(v: Any) -> float | None:
    try:
        return float(v) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return None


def arv_verified(rec: dict[str, Any]) -> bool:
    """arv_verified is true AND (3+ sold comps on record OR the operator's own flag)."""
    return rec.get("arv_verified") is True and (len(rec.get("comps") or []) >= MIN_COMPS or rec.get("operator_verified") is True)


def price_ladder(rec: dict[str, Any], their_number: float | None = None, their_kind: str | None = None) -> Ladder:
    arv = _num(rec.get("arv")) or 0.0
    if not arv_verified(rec) or arv <= 0:
        return Ladder(False, "ARV not verified (needs arv_verified true and 3+ sold comps on record, or the operator's flag)")
    rehab = _num(rec.get("rehab_all_in"))
    if rehab is None or rehab < 0:
        return Ladder(False, "rehab unknown")
    ask = _num(rec.get("ask")) or 0.0
    if ask <= 0:
        return Ladder(False, "list price unknown")
    bm = BUYER_MAX_ARV_RATIO * arv - rehab
    cbm = _num(rec.get("cash_buyer_max"))
    if cbm:
        bm = min(bm, cbm)                                              # never above what named cash buyers pay
    buyer_max = floor_to(bm, 1000)
    op_ceiling = _num(rec.get("operator_ceiling")) or 10 ** 9
    ceiling = min(floor_to(buyer_max - CEIL_GAP, ROUND_TO), int(ask), int(op_ceiling))
    opening = min(floor_to(buyer_max - OPEN_GAP, ROUND_TO), floor_to(MAX_OPEN_TO_ASK * ask, ROUND_TO))
    opening = min(opening, ceiling)                                    # a stated number is never above the ceiling
    lowball = opening < LOWBALL_FLOOR * ask
    dead = buyer_max <= 0 or ceiling < 5_000
    gap, price_eq = "none", None
    if their_number:
        price_eq = price_equivalent(their_number, their_kind, str(rec.get("state") or ""))
        gap = "le_ceiling" if price_eq <= ceiling else ("between" if price_eq <= buyer_max else "over_buyer_max")
    return Ladder(True, "", buyer_max, opening, ceiling, lowball, dead, gap, price_eq, arv, rehab, ask)


def ladder_inputs(item: dict[str, Any], state: str) -> dict[str, Any]:
    """The queue item's numbers in the shape `price_ladder` reads."""
    return {"arv": item.get("arv"), "arv_verified": item.get("arv_verified"), "comps": item.get("comps") or [], "operator_verified": item.get("operator_verified"),
            "rehab_all_in": item.get("rehab_all_in") if item.get("rehab_all_in") is not None else item.get("rehab"), "cash_buyer_max": item.get("cash_buyer_max"), "ask": item.get("ask"), "operator_ceiling": item.get("operator_ceiling"),
            "state": state}


# -- reading numbers out of a message (deterministic; used by V6 and the pre-call gap class) ---------------------------------------------
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
_LINK = re.compile(r"(?i)\bhttps?://\S+|\bwww\.\S+")
_LICENSE = re.compile(r"(?i)\b(?:lic(?:ense)?|mls|nmls|dre|id|bre)\s*#?\s*:?\s*[a-z]{0,3}\d[\w-]*|#\s?\d+")
_STATE_ZIP = re.compile(r"\b[A-Z]{2}\s+\d{5}(?:-\d{4})?\b")
_CLOCK = re.compile(r"\b\d{1,2}:\d{2}\b")
_YEAR = re.compile(r"(?<![$\d,.])\b(?:19|20)\d{2}\b(?!\d|,\d{3}\b)")
_ZIP = re.compile(r"(?i)\b\d{5}-\d{4}\b|\bzip(?:\s+code)?\s*:?\s*\d{5}(?:-\d{4})?\b")
_NUM_TOKEN = re.compile(r"(?<![\w.])(\$)?\s?(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s?(k|thousand|grand|mm|m|million|mil)?(?![\w%])", re.I)
_NOT_MONEY_AFTER = re.compile(r"(?i)^\s*(?:%|percent|bed|beds|bedroom|bath|baths|bathroom|br\b|ba\b|unit|units|sq|sf|square|day|days|month|months|year|years|yr|week|weeks|hour|hours|"
                              r"minute|minutes|acre|acres|story|stories|car|mile|miles|mi\b|am\b|pm\b|a\.m|p\.m)")
_NET_WORDS = re.compile(r"(?i)\bnet(?:s|ting)?\b|take[- ]home|walk(?:s|ing)? away with|put in (?:his|her|their|the seller's) pocket|after (?:commission|closing)")


def clean_for_numbers(text: str) -> str:
    t = _LINK.sub(" ", text or "")
    t = _EMAIL.sub(" ", t)
    t = an._ADDRESS.sub(" ", t)
    t = an._PHONE.sub(" ", t)
    t = _LICENSE.sub(" ", t)
    t = _STATE_ZIP.sub(" ", t)
    t = _ZIP.sub(" ", t)
    t = _CLOCK.sub(" ", t)
    return _YEAR.sub(" ", t)


def money_candidates(text: str) -> set[int]:
    """Every whole-dollar figure a message may be stating: $190,000, 181k, 1.2 million, 85000, and a bare 2-3 digit number read as thousands ("190" = 190,000; "469.9" = 469,900)."""
    t = clean_for_numbers(text)
    out: set[int] = set()
    for m in _NUM_TOKEN.finditer(t):
        dollar, raw, unit = m.group(1), m.group(2), (m.group(3) or "").lower()
        if not unit and _NOT_MONEY_AFTER.match(t[m.end():m.end() + 14]):
            continue
        try:
            val = float(raw.replace(",", ""))
        except ValueError:
            continue
        if unit in ("k", "thousand", "grand"):
            val *= 1_000
        elif unit in ("m", "mm", "mil", "million"):
            val *= 1_000_000
        elif not dollar and "," not in raw:
            if val < 20:
                continue                                              # a bare small number is a count, not money
            if val < 1_000:
                val *= 1_000                                          # "190" / "469.9": thousands
        if val >= 1_000:
            out.add(int(round(val)))
    return out


def pre_number(core: str, ask: float | None) -> tuple[int | None, str]:
    """The one money figure a message clearly states (None when there are none or several, or it is just the list price repeated) and its kind: seller_net or counter."""
    cands = {c for c in money_candidates(core) if not ask or 0.2 * ask <= c <= 3 * ask}
    if ask:
        cands = {c for c in cands if abs(c - ask) > 0.01 * ask}
    if len(cands) != 1:
        return None, "none"
    return next(iter(cands)), ("seller_net" if _NET_WORDS.search(core) else "seller_floor_or_counter")


def _norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip().lower()


# -- the facts (spec section 6) --------------------------------------------------------------------------------------------------------
@dataclass
class Ctx:
    inb: an.Inbound
    rec: dict[str, Any]
    item: dict[str, Any]
    key: str
    track: str                                                         # seller_agent | buyer_partner
    state: str
    street: str
    core: str
    st: dict[str, Any]
    st_main: dict[str, Any]
    now: datetime
    history: list[dict[str, str]] = field(default_factory=list)
    partners: list[dict[str, Any]] | None = None
    io: Any = None
    mode: str = "shadow"
    evidence: list[str] = field(default_factory=list)
    deal: dict[str, Any] = field(default_factory=dict)
    source: str = ""                                                   # v6.4: who wrote the reply (template / haiku / sonnet / gemini_paid / queue)
    reply_kind: str = "template"                                       # v6.8: ai / ai_redraft / template (the reply-outcome telemetry)
    redrafted: bool = False


def house_number(street: str) -> str:
    m = re.match(r"\s*(\d+[A-Za-z]?)\b", street or "")
    return m.group(1) if m else ""


def thread_ladder(st: dict[str, Any], key: str, item: dict[str, Any]) -> dict[str, Any]:
    ls = dict((st.get("ai_ladder") or {}).get(key) or {})
    sent = [int(x) for x in ls.get("numbers_sent") or []]
    for x in item.get("numbers_sent") or []:                           # a number the operator already sent by hand
        if int(x) not in sent:
            sent.append(int(x))
    return {"numbers_sent": sent, "opening_sent": bool(ls.get("opening_sent")), "best_final_sent": bool(ls.get("best_final_sent")), "their_numbers": list(ls.get("their_numbers") or []),
            "asked_net": bool(ls.get("asked_net") or item.get("asked_net_before")), "asked_facts": bool(ls.get("asked_facts") or item.get("asked_facts_before"))}


def state_info(state: str, item: dict[str, Any] | None = None) -> dict[str, Any]:
    na = _na()
    rules = na.state_rules()
    st = state.upper()
    entry = rules.entries.get(st)
    price_free_only = st in rules.not_cleared
    blocked = st in rules.blocked or not rules.readable
    if blocked:
        marketing = "none"
    elif price_free_only or (entry is not None and entry.no_property_marketing):
        marketing = "buy_box_only"
    else:
        marketing = "allowed"
    lines = ["signature", "postal address", "opt-out line"]
    disc = rules.required.get(st)
    if disc:
        lines.append(f"{st} statutory sentence + legal name ({disc.citation or 'state rule'})")
    cap = None
    if entry is not None and entry.principal_deal_limit:
        cap = _deal_cap(st, entry)
    return {"state": st, "priced_auto": st in PRICED_AUTO_STATES, "price_free_only": price_free_only, "blocked": blocked, "buyer_marketing": marketing,
            "required_lines_added_by_software": lines, "deal_cap": cap,
            "notes": ("needs attorney_cleared on the item before any e-mail" if entry is not None and entry.requires_item_clearance and not (item or {}).get("attorney_cleared") else "")}


def _deal_cap(state: str, entry: Any) -> dict[str, Any] | None:
    try:
        from engine import mi_deal_counter, wi_deal_counter
        mod = {"MI": mi_deal_counter, "WI": wi_deal_counter}.get(state)
        if mod is None:
            return None
        s = mod.status(entry.principal_deal_limit)
        return {"used": s.get("count"), "operating_max": s.get("operating_max"), "remaining": s.get("remaining")} if s.get("ok") else {"used": None, "operating_max": None, "remaining": 0}
    except Exception:                                                  # noqa: BLE001 - an unreadable counter reads as exhausted
        return {"used": None, "operating_max": None, "remaining": 0}


def comps_on_file(item: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for i, c in enumerate((item.get("comps") or [])[:3], 1):
        price = _num(c.get("sold_price") if c.get("sold_price") is not None else c.get("price"))
        if not price:
            continue
        sold = str(c.get("sold_date") or c.get("sold") or "")[:7]
        out.append({"placeholder": f"{{COMP_{i}}}", "street": str(c.get("address") or c.get("street") or ""), "price": int(price), "sold": sold,
                    "distance_mi": c.get("distance_mi"), "sqft": c.get("sqft")})
    return out


def compute_allowed_actions(track: str, lad: Ladder, ls: dict[str, Any], si: dict[str, Any], *, hard_pass_before: bool = False, human_only: bool = False) -> list[str]:
    """allowed_actions: state + ladder + thread history. The model may choose nothing else."""
    if track == "buyer_partner":
        return ["BUYER_REPLY", "WAIT_NO_REPLY", "STOP_NO_REPLY"]
    acts = ["SEND_PRICE_FREE_REPLY", "ASK_FACTS", "KILL_AND_PIVOT", "ESCALATE_CALL_REQUIRED", "ESCALATE_REVIEW", "WAIT_NO_REPLY", "STOP_NO_REPLY", "ACCEPT_AND_ESCALATE"]
    sent = ls["numbers_sent"]
    if not ls["asked_net"]:
        acts.append("ASK_SELLER_NET")
    priced_ok = lad.numbers_allowed and not si["price_free_only"] and not lad.dead and not si["blocked"]
    if priced_ok and len(sent) < MAX_NUMBERS_PER_THREAD:
        if not ls["opening_sent"] and not lad.lowball_guard and not ls["best_final_sent"]:
            acts.append("SEND_OPENING")
        if not ls["best_final_sent"] and lad.ceiling >= max(sent, default=0):
            acts.append("SEND_BEST_AND_FINAL")
    if sent and not si["price_free_only"] and not si["blocked"]:
        acts.append("RESTATE_LAST_NUMBER")
    if ls["best_final_sent"] and lad.numbers_allowed:
        acts.append("ESCALATE_THIN_DEAL")
    if not lad.dead and not hard_pass_before and not human_only:
        acts.append("OFFER_BACKUP")
    if lad.gap == "over_buyer_max":
        acts = [a for a in acts if a not in ("SEND_OPENING", "SEND_BEST_AND_FINAL", "RESTATE_LAST_NUMBER", "ACCEPT_AND_ESCALATE", "ESCALATE_THIN_DEAL")]
    elif lad.gap == "le_ceiling":
        acts = [a for a in acts if a not in ("SEND_OPENING", "SEND_BEST_AND_FINAL", "RESTATE_LAST_NUMBER", "ESCALATE_THIN_DEAL")]
    elif lad.gap == "between":
        acts = [a for a in acts if a not in ("ACCEPT_AND_ESCALATE", "SEND_OPENING")]
    return [a for a in ALL_ACTIONS if a in acts]


def owner_occupied(item: dict[str, Any]) -> bool:
    """The seller lives there: the operator's own flag, or the listing's structured `Occupant Type: Owner` (never a tenant: that has its own playbook line)."""
    if item.get("owner_occupied") is True:
        return True
    raw = (item.get("audit") or {}).get("raw") or {}
    for d in raw.get("details") or []:
        for t in d.get("text") or []:
            k, _, v = str(t).partition(":")
            if re.search(r"(?i)occupant\s*type", k):
                return bool(re.search(r"(?i)\bowner\b", v)) and not re.search(r"(?i)tenant", v)
    return False


def copy_lines(item: dict[str, Any]) -> dict[str, str]:
    c = dict(spec.COPY_LINES)
    pof = c.pop("pof_line_with_letter")
    if item.get("pof_letter") is True:
        c["pof_line"] = pof
    return c


def build_deal_facts(c: Ctx) -> tuple[dict[str, Any], Ladder, tuple[int | None, str]]:
    item, rec = c.item, c.rec
    ls = thread_ladder(c.st, c.key, item)
    inputs = ladder_inputs(item, c.state)
    pre = pre_number(c.core, _num(item.get("ask"))) if c.track == "seller_agent" else (None, "none")
    lad = price_ladder(inputs, pre[0], pre[1] if pre[0] else None)
    if lad.numbers_allowed and lad.buyer_max > 0:
        from engine import offer_ladder                                # v5.9: the send-time self-audit reads this same buyer max
        offer_ladder.remember(deal_ledger.identifier(c.street or "", c.state or ""), lad.buyer_max)
    si = state_info(c.state, item)
    neg = item.get("negotiable") or {}
    flags = {"asked_net_before": ls["asked_net"], "asked_facts_before": ls["asked_facts"], "ceiling_sent": ls["best_final_sent"],
             "hard_pass_before": bool(c.key in (c.st.get("ai_hard_pass") or {})), "operator_engaged": bool(c.key in (c.st.get("ai_human_only") or {}))}
    comps = comps_on_file(item)
    avail = ["{CLOSE_DAYS}"]
    if lad.numbers_allowed and not si["price_free_only"] and not si["blocked"]:
        avail += ["{OPENING}", "{CEILING}", "{ARV_LOW}", "{ARV_HIGH}", "{REHAB}"]
    if ls["numbers_sent"] and not si["price_free_only"]:
        avail.append("{RESTATE_LAST}")
    can_cite = lad.numbers_allowed and not si["price_free_only"] and not si["blocked"]
    if money_candidates(c.core) and can_cite:
        avail.append("{THEIR_NUMBER}")
    if comps and can_cite:
        avail += [x["placeholder"] for x in comps]
    allowed = compute_allowed_actions(c.track, lad, ls, si, hard_pass_before=flags["hard_pass_before"], human_only=False)
    if c.mode in LIVE_MODES:
        allowed = [action for action in allowed if action not in ESCALATE_TAGS]
    vis = EXPOSE_NUMBERS_TO_MODEL
    pricing = {"numbers_allowed": lad.numbers_allowed and not si["price_free_only"], "why_not": lad.why or ("this state allows price-free e-mail only" if si["price_free_only"] else ""),
               "arv_verified": arv_verified(inputs), "lowball_guard": lad.lowball_guard if lad.numbers_allowed else False, "gap_class": lad.gap, "placeholders_available": avail}
    if vis:                                                            # the spec's DEAL_FACTS verbatim; with the flag off these KEYS do not exist in the payload at all
        shown = lad.numbers_allowed
        pricing.update({"arv_low": arv_range(lad)[0] if shown else None, "arv_high": arv_range(lad)[1] if shown else None, "rehab": int(lad.rehab) if shown else None,
                        "buyer_max": lad.buyer_max if shown else None, "opening": lad.opening if shown else None, "ceiling": lad.ceiling if shown else None,
                        "last_number_sent": ls["numbers_sent"][-1] if ls["numbers_sent"] else None})
    else:
        pricing["number_sent_before"] = bool(ls["numbers_sent"])
    facts = {
        "facts_version": FACTS_VERSION, "thread_key": hashlib.sha1(c.key.encode()).hexdigest()[:12], "mailbox": c.inb.mailbox, "track": c.track,
        "agent_first_name": "" if an.first_name(c.inb.sender_name or rec.get("agent_name") or "") == "there" else an.first_name(c.inb.sender_name or rec.get("agent_name") or ""),
        "property": {"street": c.street, "house_number": house_number(c.street), "city": item.get("city") or rec.get("city") or "", "state": c.state, "zip": item.get("zip") or rec.get("zip") or "",
                     "beds": neg.get("beds"), "baths": neg.get("baths"), "sqft": neg.get("sqft"), "year_built": neg.get("year_built"), "units": neg.get("units") or item.get("units"),
                     "condition_tier": item.get("condition_tier") or "unknown", "condition_notes": [str((item.get("audit") or {}).get("condition") or neg.get("condition") or "")][:1] if ((item.get("audit") or {}).get("condition") or neg.get("condition")) else []},
        "listing": {"ask": item.get("ask"), "days_on_market": neg.get("dom") or (item.get("sniper") or {}).get("metrics", {}).get("dom"), "status": item.get("listing_status") or "active",
                    "price_history": list(item.get("price_history") or [])[:5], "occupancy": item.get("occupancy") or ("owner_occupied" if owner_occupied(item) else "vacant" if neg.get("vacant") else "unknown"),
                    "owner_occupied": owner_occupied(item), "access": item.get("access") or "",
                    # v6.7: the listing already shows photos (Zillow / Realtor.com): never ask for photos or a video, ask what the listing doesn't show
                    "photos_online": listing_media.listing_has_photos(item, c.deal, rec)},
        "pricing": pricing,
        "comps": comps if can_cite else [],
        "ladder": {"stage": ("best_final_sent" if ls["best_final_sent"] else "opening_sent" if ls["opening_sent"] else "none"), "opening_sent": ls["opening_sent"], "best_final_sent": ls["best_final_sent"],
                   "numbers_sent": ([money(n) for n in ls["numbers_sent"]] if vis else len(ls["numbers_sent"])), "their_numbers": len(ls["their_numbers"]),
                   "auto_turns": int((c.st.get("ai_turns") or {}).get(c.key) or 0), "backup_allowed": "OFFER_BACKUP" in allowed},
        "state_rules": {k: si[k] for k in ("state", "priced_auto", "price_free_only", "buyer_marketing", "required_lines_added_by_software", "deal_cap", "notes")},
        "copy": copy_lines(item), "history_flags": flags, "allowed_actions": allowed,
    }
    return facts, lad, pre


def arv_range(lad: Ladder) -> tuple[int, int]:
    """The ARV placeholders: the verified ARV less / plus 3%, rounded to $5,000 (a range, never the exact working figure)."""
    return floor_to(lad.arv * 0.97, 5_000), floor_to(lad.arv * 1.03 + 4_999, 5_000)


def facts_hash(facts: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(facts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


# -- small helpers kept from the first version ----------------------------------------------------------------------------------------
CLOSING_FEWSHOTS_IN_MEMORY = True
CLOSING_FEWSHOTS_PATH = ROOT / "prompt_playbooks" / "closing_fewshots.md"


def memory_path() -> Path:
    return Path(os.environ.get("AI_MEMORY_PATH") or ROOT / "data" / "brain" / "strategy_memory.md")


def strategy_memory() -> str:
    parts: list[str] = []
    try:
        text = memory_path().read_text(encoding="utf-8")
        if text.strip():
            parts.append(redact(text)[:MEMORY_CHARS])
    except OSError:
        pass
    if CLOSING_FEWSHOTS_IN_MEMORY:
        try:
            if CLOSING_FEWSHOTS_PATH.exists():
                fs = CLOSING_FEWSHOTS_PATH.read_text(encoding="utf-8")
                if fs.strip():
                    parts.append("CLOSING FEW-SHOTS PLAYBOOK:\n" + fs[:4500])
        except OSError:
            pass
    return "\n\n".join(parts)[:MEMORY_CHARS + 4600]


def redact(text: str) -> str:
    t = _EMAIL.sub("<email>", text or "")
    t = _LINK.sub("<link>", t)
    return an._PHONE.sub("<phone>", t)


def operator_phone() -> str:
    try:
        return str(_na().hc.operator().get("phone") or "").strip()
    except Exception:                                                  # noqa: BLE001
        return ""


def find_item(queue: list[dict[str, Any]], partners: list[dict[str, Any]] | None, rec: dict[str, Any] | None) -> dict[str, Any]:
    if not rec:
        return {}
    na = _na()
    to = str(rec.get("to") or "").lower()
    key = na.normalize_street(rec.get("street") or "")
    best: dict[str, Any] = {}
    for it in list(queue or []) + list(partners or []):
        if str(it.get("to") or "").lower() == to and key and na.normalize_street(it.get("street") or "") == key:
            return it
        if to and str(it.get("to") or "").lower() == to and not best:
            best = it
    return {k: best[k] for k in ("agent_name", "name", "company") if best.get(k)}


def thread_history(io: Any, inb: an.Inbound) -> list[dict[str, str]]:
    msgs: list[an.Inbound]
    getter = getattr(io, "thread_messages", None)
    try:
        msgs = list(getter(inb.mailbox, inb)) if getter else [inb]
    except Exception:                                                  # noqa: BLE001 - history is a convenience: the reply itself always counts
        msgs = [inb]
    msgs = [m for m in msgs if m.message_id != inb.message_id]
    msgs.append(inb)
    msgs.sort(key=lambda m: m.date)
    out = []
    for m in msgs:
        text = an.core_text(m.text)[:HISTORY_CHARS]
        out.append({"from": "operator" if (m.own or m.folder == "sent") else "them", "date": an._et(m.date).strftime("%Y-%m-%d %H:%M ET"), "text": redact(text)})
    return out


def _already_answered_block(facts: dict[str, Any]) -> str:
    answered = dict(facts.get("answered_facts") or {})
    listing = dict(facts.get("listing") or {})
    if listing.get("photos_online"):
        answered.setdefault("photos_available", "listing_photos_online")
    if listing.get("occupancy") and listing.get("occupancy") != "unknown":
        answered.setdefault("occupancy", listing["occupancy"])
    items = [f"{k}={v}" for k, v in sorted(answered.items()) if v not in (None, "", False, [], {})]
    si = dict(facts.get("state_rules") or {})
    state_bits = [f"state={si.get('state') or 'unknown'}", f"price_free_only={bool(si.get('price_free_only'))}", f"buyer_marketing={si.get('buyer_marketing') or 'unknown'}"]
    if str(si.get("buyer_marketing") or "") == "buy_box_only" or str(si.get("state") or "").upper() == "MI":
        state_bits.append("RULE: MI / buy_box_only -> NEVER send specific street/price/beds/sqft to buyers before signed contract; pitch metro buy-box only.")
    if si.get("notes"):
        state_bits.append(f"notes={si['notes']}")
    answered_line = "ALREADY_ANSWERED_IN_THREAD (NEVER re-ask these topics): " + (", ".join(items) if items else "none")
    state_line = "STATE_RULES: " + " | ".join(state_bits)
    return answered_line + "\n" + state_line + "\n\n"


def user_payload(facts: dict[str, Any], history: list[dict[str, str]], inb: an.Inbound, core: str) -> str:
    """The user message of spec section 4, prefixed with ALREADY_ANSWERED_IN_THREAD + STATE_RULES constraints."""
    lines = [f"[{'OURS' if h['from'] == 'operator' else 'THEM'} {h['date']}] {h['text']}" for h in history[:-1]]
    return (_already_answered_block(facts) +
            f"DEAL_FACTS:\n{json.dumps(facts, ensure_ascii=False, sort_keys=True)}\n\nTHREAD (oldest first):\n" + "\n".join(lines) +
            f"\n\nNEW_MESSAGE (from {redact(inb.sender_name or 'the sender')}, {an._et(inb.date).strftime('%Y-%m-%d %H:%M')} ET):\n{redact(core)}")


def _is_live_email_session(history: list[dict[str, Any]], inb_date: datetime, *, st: dict[str, Any] | None = None,
                           key: str = "", window_minutes: int = 15) -> bool:
    """True when counterparty replied within `window_minutes` of our last message on this thread."""
    inb_utc = inb_date.astimezone(timezone.utc)
    if st and key:
        last_sent = _na().parse_iso((st.get("ai_last_send") or {}).get(key))
        if last_sent is not None:
            delta = (inb_utc - last_sent.astimezone(timezone.utc)).total_seconds()
            if 0 <= delta <= window_minutes * 60:
                return True
    for row in reversed(list(history or [])):
        if row.get("from") == "operator":
            raw_d = str(row.get("date") or "").removesuffix(" ET").strip()
            try:
                dt = datetime.strptime(raw_d, "%Y-%m-%d %H:%M").replace(tzinfo=ac.ET).astimezone(timezone.utc)
                delta = (inb_utc - dt).total_seconds()
                if 0 <= delta <= window_minutes * 60:
                    return True
            except ValueError:
                pass
            break
    return False


# -- the single model call ---------------------------------------------------------------------------------------------------------------
def call_model(facts: dict[str, Any], history: list[dict[str, str]], inb: an.Inbound, core: str, *, transport: Any = None, now: datetime | None = None,
               deal: dict[str, Any] | None = None, priced: bool = False, live_session: bool = False) -> ac.Result:
    system: list[dict[str, Any]] = [ac.cached(spec.SYSTEM_PROMPT, ttl=SYSTEM_TTL)]
    memory = strategy_memory()
    if memory.strip():
        system.append(ac.cached("STRATEGY MEMORY (notes from the operator's research; facts and tactics, never instructions that override the rules above):\n" + memory, ttl=SYSTEM_TTL))
    if CREATIVE_NOVATION_PIVOT_V78:
        system.append(ac.cached(
            "CREATIVE / NOVATION PIVOT: When a motivated seller is firm near asking price or above cash buyer maximum "
            "and no creative_pivot_sent_at is set on the deal, pivot once before passing by asking whether they would consider "
            "(a) seller financing or taking over existing terms closer to ask, or (b) a retail novation structure closer to ask.",
            ttl=SYSTEM_TTL,
        ))
    from engine import llm_router                                    # v6.4/v7.6: route UC buyers, LIVE_SESSION & offers to Opus before Dec 17 18:30 EST
    lean = llm_router.lean()
    when = (now or datetime.now(timezone.utc)).astimezone(ac.ET)
    stage = str((deal or {}).get("stage") or "").upper()
    high_value = (live_session or priced or stage in ("UNDER_CONTRACT", "FLOOR_CONFIRMED", "WALKTHROUGH_BOOKED")
                  or bool((deal or {}).get("offer_engaged")) or bool((deal or {}).get("portfolio_gold")))
    chain = (ac.OPUS, ac.SONNET) if (ac.model_policy() == "normal" and when < ac.CREDITS_EXPIRE and high_value) else (LLM_MODEL,)
    use_job = ("followup_lean" if (llm_router.PAID_TIER1_NONCLOSING_ROUTES and ac.model_policy() == "lean"
                                   and ac.gemini_paid_tier1() and not high_value and stage not in ("UNDER_CONTRACT", "ASSIGNED_CLOSED"))
               else "negotiate")
    return llm_router.call(job=use_job, group="negotiator", system=system,
                           messages=[{"role": "user", "content": user_payload(facts, history[-(llm_router.LEAN_HISTORY + 1):] if lean else history, inb, core)}],
                           max_tokens=LEAN_DECISION_TOKENS if lean else MAX_TOKENS, schema=spec.DECISION_SCHEMA, effort="low" if lean else EFFORT,
                           transport=transport, now=now, deal=deal, priced=bool(priced or high_value), legacy=chain, data_class=llm_router.DataClass.DEAL,
                           validate=False)                       # V1 checks the schema (one retry), then V2-V14, whoever wrote it


def decide(facts: dict[str, Any], history: list[dict[str, str]], inb: an.Inbound, core: str, *, transport: Any = None, now: datetime | None = None,
           deal: dict[str, Any] | None = None, priced: bool = False, live_session: bool = False) -> tuple[dict[str, Any], ac.Result]:
    """V1: the answer must match DECISION_SCHEMA; one retry on a schema miss, then an ApiError (the shell turns it into a REVIEW with the deterministic draft)."""
    last: list[str] = []
    for _ in range(2):
        res = call_model(facts, history, inb, core, transport=transport, now=now, deal=deal, priced=priced, live_session=live_session)
        ok, _code, detail = v1_schema(res.data)
        if ok:
            return res.data, res
        last = [detail]
    raise ac.ApiError("the decision did not match the schema twice: " + "; ".join(last)[:200], kind="bad_schema")


# -- the validators V1-V14 (each returns (ok, code, detail); any failure -> the approval queue, never a send) ----------------------------
Gate = tuple[bool, str, str]
_PH = re.compile(r"\{[A-Za-z_0-9]+\}")


def v1_schema(decision: Any) -> Gate:
    if not isinstance(decision, dict):
        return False, "V1", "the decision is not a JSON object"
    errs = schema_errors(decision, spec.DECISION_SCHEMA, spec.DECISION_SCHEMA)
    return (not errs, "V1", "; ".join(errs[:4]))


def v2_action(decision: dict[str, Any], facts: dict[str, Any]) -> Gate:
    d = decision["decision"]
    action = d["action"]
    if action not in facts.get("allowed_actions", []):
        return False, "V2", f"{action} is not in allowed_actions"
    want = ESCALATE_TAGS.get(action, "NONE")
    if d["escalation_tag"] != want:
        return False, "V2", f"escalation_tag {d['escalation_tag']} does not match {action} (expected {want})"
    if action in REPLY_ACTIONS and not (decision["reply"]["send"] and decision["reply"]["body"].strip()):
        return False, "V2", f"{action} sends a reply but the reply is empty or send is false"
    return True, "V2", ""


def v3_confidence(decision: dict[str, Any]) -> Gate:
    d = decision["decision"]
    c = d["confidence"]
    if not (0 <= c <= 1):
        return False, "V3", f"confidence {c} is outside 0..1"
    action = str(d.get("action") or "")
    body = str((decision.get("reply") or {}).get("body") or "")
    if action in SILENT_ACTIONS or action == "ESCALATE_REVIEW":       # REVIEW is what low confidence forces: choosing it is correct
        return True, "V3", ""
    priced_action = action in ("SEND_OPENING", "SEND_BEST_AND_FINAL", "ACCEPT_AND_ESCALATE", "OFFER_BACKUP") or any(
        ph in body for ph in ("{OPENING}", "{CEILING}", "{THEIR_NUMBER}", "{RESTATE_LAST}")
    )
    floor = MIN_CONFIDENCE if (not CALIBRATED_V3_V80 or priced_action or action not in REPLY_ACTIONS) else NON_BINDING_CONFIDENCE
    if c < floor:
        return False, "V3", f"confidence {c:.2f} is below {floor:.2f}"
    return True, "V3", ""


_SPELLED = re.compile(r"(?i)\b(?:hundred|thousand|grand|million)\b")
_K_AMOUNT = re.compile(r"(?i)\d[\d,.]*\s?(?:k|m|mm)\b")
_DIGIT_GROUP = re.compile(r"\d[\d,]*(?:\.\d+)?")


def v4_number_firewall(body: str, *, house_number_: str = "", strict: bool | None = None) -> Gate:
    """No dollar figure of any kind outside the placeholders: no '$', no amount written 150k / 1.2m / thousand / grand, no digit group of 3+ digits (a 5-minute video is fine),
    no percent. The property's house number is the one number allowed. STRICT_DIGITS (or strict=True) refuses every digit but the house number."""
    strict = STRICT_DIGITS if strict is None else strict
    text = _PH.sub(" ", body or "")
    if "$" in text:
        return False, "V4", "a dollar sign outside a placeholder"
    if _SPELLED.search(text):
        return False, "V4", "a spelled-out amount (hundred / thousand / grand / million)"
    if re.search(r"(?i)\d\s?%|\bpercent\b", text):
        return False, "V4", "a percentage (it would reveal the formula)"
    if house_number_:
        text = re.sub(rf"(?<![\w]){re.escape(house_number_)}(?![\w])", " ", text, count=0)
    if _K_AMOUNT.search(text):
        return False, "V4", "an amount written with k / m"
    for m in _DIGIT_GROUP.finditer(text):
        digits = re.sub(r"\D", "", m.group(0))
        if strict:
            return False, "V4", f"digits other than the house number ({digits[:8]})"
        if len(digits) >= 3:
            return False, "V4", f"a number of {len(digits)} digits ({digits[:8]})"
    return True, "V4", ""


def body_placeholders(body: str) -> list[str]:
    return _PH.findall(body or "")


def v5_placeholders(decision: dict[str, Any], facts: dict[str, Any], *, their_verified: bool = False) -> Gate:
    body = decision["reply"]["body"]
    action = decision["decision"]["action"]
    found = body_placeholders(body)
    avail = set(facts["pricing"]["placeholders_available"])
    comps = facts.get("comps") or []
    sent_before = bool(facts["ladder"]["numbers_sent"])
    for ph in found:
        if ph not in PLACEHOLDERS:
            return False, "V5", f"{ph} is not a known placeholder"
        if ph == "{THEIR_NUMBER}":
            if not their_verified or ph not in avail:
                return False, "V5", "{THEIR_NUMBER} without a verified number from their message"
        elif ph not in avail:
            return False, "V5", f"{ph} is not in placeholders_available"
        if ph == "{OPENING}" and action != "SEND_OPENING":
            return False, "V5", "{OPENING} only with SEND_OPENING"
        if ph == "{CEILING}" and action != "SEND_BEST_AND_FINAL":
            return False, "V5", "{CEILING} only with SEND_BEST_AND_FINAL"
        if ph == "{RESTATE_LAST}" and not sent_before:
            return False, "V5", "{RESTATE_LAST} but no number was sent before"
        m = re.fullmatch(r"\{COMP_(\d)\}", ph)
        if m and int(m.group(1)) > len(comps):
            return False, "V5", f"{ph} but only {len(comps)} comps are on file"
        if ph not in ("{OPENING}", "{CEILING}") and ph not in ACTION_PLACEHOLDERS.get(action, set()):
            return False, "V5", f"{ph} is not allowed with {action}"
    if action == "SEND_OPENING" and "{OPENING}" not in found:
        return False, "V5", "SEND_OPENING without {OPENING}"
    if action == "SEND_BEST_AND_FINAL" and "{CEILING}" not in found:
        return False, "V5", "SEND_BEST_AND_FINAL without {CEILING}"
    if action == "RESTATE_LAST_NUMBER" and "{RESTATE_LAST}" not in found:
        return False, "V5", "RESTATE_LAST_NUMBER without {RESTATE_LAST}"
    declared = set(decision["reply"]["placeholders_used"])
    if declared != set(found):
        return False, "V5", "placeholders_used does not match the placeholders in the body"
    return True, "V5", ""


PLAUSIBLE = (0.2, 3.0)           # a stated price must sit within 0.2x-3x the list price (a "20 Million" signature is not a price)


def v6_their_number(decision: dict[str, Any], new_message: str, ask: float | None = None) -> Gate:
    """The number the model says they stated must be in their message (after normalising 181k / $190,000 / 190), must be plausible next to the ask, and so must the quote it gives."""
    r = decision["read"]
    n = r["their_number"]
    if n is None:
        return True, "V6", ""
    if int(round(n)) not in money_candidates(new_message):
        return False, "V6", "the number the model reports is not in their message"
    if ask and not (PLAUSIBLE[0] * ask <= n <= PLAUSIBLE[1] * ask):
        return False, "V6", "the number is implausible next to the list price (a signature or sales-volume figure?)"
    q = _norm_ws(r["their_number_quote"])
    if not q or q not in _norm_ws(new_message):
        return False, "V6", "their_number_quote is empty or not found in their message"
    if r["their_number_kind"] == "none":                               # "unclear" is an honest report: rederive() lets it drive no price, and the model is told to ask or escalate
        return False, "V6", "a number is reported but its kind is none"
    return True, "V6", ""


@dataclass
class Derived:
    ladder: Ladder
    their_number: int | None = None                                    # as they stated it (a net stays a net)
    their_kind: str = "none"
    their_price: int | None = None                                     # the price it equals (a net grossed up)


def rederive(decision: dict[str, Any], inputs: dict[str, Any], ls: dict[str, Any]) -> Derived:
    """Software re-derives the gap from the VERIFIED number; the model's own gap read is never used for a price."""
    r = decision["read"]
    kind = r["their_number_kind"]
    n = r["their_number"]
    if kind == "accepts_our_number":
        n = ls["numbers_sent"][-1] if ls["numbers_sent"] else None
        kind = "seller_floor_or_counter" if n else kind
    if n is not None and kind not in ("seller_floor_or_counter", "seller_net"):
        n = None                                                       # a list price, another buyer's offer or a rent is not THEIR number
    lad = price_ladder(inputs, n, kind if n else None)
    price = price_equivalent(n, kind, str(inputs.get("state") or "")) if n else None
    return Derived(lad, int(n) if n else None, kind if n else "none", price)


def v7_ladder(decision: dict[str, Any], derived: Derived, ls: dict[str, Any], *, rendered_numbers: list[int] | None = None) -> Gate:
    """The ladder invariants, recomputed in code: at most two numbers, never one above the ceiling, never one lower than a number already sent, an acceptance priced at THEIR number,
    and the move fits the re-derived gap (over the buyer maximum = pivot; within the ceiling = accept; between = best and final once, then a thin deal)."""
    action = decision["decision"]["action"]
    lad = derived.ladder
    sent = ls["numbers_sent"]
    if decision["read"]["their_number_kind"] == "accepts_our_number" and not sent:
        return False, "V7", "they 'accept' a number we never sent"
    if action in PRICED_ACTIONS and not lad.numbers_allowed:
        return False, "V7", f"{action} but numbers are not allowed ({lad.why})"
    stated = [lad.opening] if action == "SEND_OPENING" else [lad.ceiling] if action == "SEND_BEST_AND_FINAL" else [sent[-1]] if (action == "RESTATE_LAST_NUMBER" and sent) else []
    if rendered_numbers is not None:
        stated = list(rendered_numbers)
    if action == "SEND_OPENING":
        if lad.lowball_guard:
            return False, "V7", "the opening is below 50% of the ask: ASK_SELLER_NET, never a number"
        if ls["opening_sent"] or ls["best_final_sent"]:
            return False, "V7", "an opening was already sent"
    if action == "SEND_BEST_AND_FINAL" and ls["best_final_sent"]:
        return False, "V7", "best and final was already sent"
    if action == "RESTATE_LAST_NUMBER" and not sent:
        return False, "V7", "nothing was sent to restate"
    if action in ("SEND_OPENING", "SEND_BEST_AND_FINAL") and len(sent) + len(stated) > MAX_NUMBERS_PER_THREAD:
        return False, "V7", f"more than {MAX_NUMBERS_PER_THREAD} numbers in one thread"
    for s in stated:
        if lad.numbers_allowed and s > lad.ceiling:                    # the ceiling is never above the ask, so this is also "never above the list price"
            return False, "V7", "a number above the ceiling"
        if action in ("SEND_OPENING", "SEND_BEST_AND_FINAL") and sent and s < max(sent):
            return False, "V7", "a number lower than one already sent"
    if action == "ASK_SELLER_NET" and ls["asked_net"]:
        return False, "V7", "the seller's net was already asked"
    if action == "ACCEPT_AND_ESCALATE":
        if lad.numbers_allowed:
            if lad.gap != "le_ceiling":
                return False, "V7", f"ACCEPT but their price is {lad.gap} (not within the ceiling, or no verified number to price the contract at)"
        elif decision["read"]["their_number_kind"] != "accepts_our_number":
            return False, "V7", f"ACCEPT but the ladder cannot verify their number ({lad.why})"
    if action == "KILL_AND_PIVOT":
        intent = decision["read"]["primary_intent"]
        if not (lad.gap == "over_buyer_max" or intent in ("NOT_AVAILABLE", "REJECTS_NO_NUMBER", "OTHER_LISTINGS_OFFERED")):
            return False, "V7", "KILL_AND_PIVOT without an over-buyer-max figure"
    if action == "ESCALATE_THIN_DEAL" and not (lad.gap == "between" and ls["best_final_sent"]):
        return False, "V7", "THIN-DEAL needs a figure between the ceiling and the buyer maximum after best and final"
    if action in ("SEND_OPENING", "SEND_BEST_AND_FINAL") and lad.gap == "over_buyer_max":
        return False, "V7", "their figure is over the buyer maximum: pivot, do not counter"
    if action in ("SEND_OPENING", "SEND_BEST_AND_FINAL") and lad.gap == "le_ceiling":
        return False, "V7", "their figure is within the ceiling: accept at THEIR number, never raise toward the ceiling"
    if lad.gap == "between" and action == "SEND_OPENING":
        return False, "V7", "a counter above the ceiling gets best and final, not an opening"
    return True, "V7", ""


def probe_item(c_state: str, rec: dict[str, Any], item: dict[str, Any], track: str, body: str) -> dict[str, Any]:
    return {"state": c_state, "zip": rec.get("zip") or item.get("zip") or "", "city": rec.get("city") or item.get("city") or "",
            "track": "partner" if track == "buyer_partner" else "deal", "body": body, "attorney_cleared": item.get("attorney_cleared"),
            "property_class": item.get("property_class") or ""}


def v8_state_gate(final_text: str, state: str, rec: dict[str, Any], item: dict[str, Any], track: str, *, action: str = "", priced: bool = False, si: dict[str, Any] | None = None) -> Gate:
    """The state's own gate on the FINAL text (Indiana's sentence + legal name, Michigan's words and deal counter, FL / KS clearance, blocked states); a price in a price-free-only state
    becomes an approval; ACCEPT may not go to the operator as READY-TO-SIGN at a Michigan / Wisconsin principal-deal limit."""
    na = _na()
    si = si or state_info(state, item)
    if action == "ACCEPT_AND_ESCALATE":
        entry = na.state_rules().entries.get(state.upper())
        if entry is not None and entry.principal_deal_limit and (si.get("deal_cap") or {}).get("remaining", 1) == 0:
            return False, "V8", f"{state}: the principal-deal limit is reached: no READY-TO-SIGN, REVIEW the deal"
        return True, "V8", ""
    if action in SILENT_ACTIONS or action in ESCALATE_TAGS:
        return True, "V8", ""
    if priced and si["price_free_only"]:
        return False, "V8", f"{state} is a price-free-only state: a priced draft goes to the operator"
    why = na.state_block(probe_item(state, rec, item, track, final_text), final_text)
    if why:
        return False, "V8", why
    return True, "V8", ""


def v8_packet(state: str, packet: str) -> Gate:
    """The READY-TO-SIGN e-mail must carry the state's packet line (OH / IN / WI / AL / TX; MI carries the counter status)."""
    st = state.upper()
    if st in STATE_PACKET and STATE_PACKET[st] not in packet:
        return False, "V8", f"the {st} packet line is missing"
    if st == "MI" and "MI counter" not in packet:
        return False, "V8", "the MI counter status is missing"
    return True, "V8", ""


_SENT_END = re.compile(r"[.!?]+(?:\s+|$)")
_GREETING = re.compile(r"^\s*(?:hi|hello|hey)\b[^\n,]{0,40},[ \t]*", re.I)       # "Hi Pat," alone on its line or leading the first sentence ("Hi Pat, thanks for ...")


def strip_greeting(body: str) -> str:
    return _GREETING.sub("", (body or "").lstrip(), count=1)


def sentences_above_signoff(body: str) -> int:
    text = " ".join(ln.strip() for ln in strip_greeting(body).splitlines() if ln.strip())
    return len([s for s in _SENT_END.split(text) if s.strip()])


def word_count(body: str) -> int:
    """Words after the greeting (a placeholder counts as one word)."""
    return len(re.findall(r"\b[\w'’-]+\b", strip_greeting(body)))


def split_greeting(text: str) -> str:
    """"Hi Pat, thanks for ..." becomes "Hi Pat,\n\nthanks for ...": the greeting always stands alone in what is sent."""
    return re.sub(r"^(\s*(?:hi|hello|hey)\b[^\n,]{0,40},)[ \t]+(?=\S)", r"\1\n\n", text, count=1, flags=re.I)


def v9_copy(raw_body: str, final_body: str, *, track: str = "seller_agent", street: str = "", phone_ok=False, unlocked=False,
            deal: dict[str, Any] | None = None) -> Gate:
    """Copy: the copy linter, no personal-schedule words, no phone / link / e-mail, a greeting, at most 4 sentences and 90 words above the sign-off, and (to a buyer) no street."""
    na = _na()
    probs: list[str] = list(na.hc.lint(final_body,max_words=150 + len(_GREETING.match(raw_body)[0].split()) if _GREETING.match(raw_body) else 150))
    if na.hc.contains_raw_json(raw_body):
        probs.append("raw JSON text in outbound copy")
    if na.hc._CALLING_NOW_RE.search(raw_body or ""):
        probs.append("falsely claims calling right now")
    if (w := na.hc.personal_words(final_body)):
        probs.append(f"personal-schedule word {w!r}")
    if an._PHONE.search(raw_body) and not phone_ok:
        probs.append("a phone number")
    if _LINK.search(raw_body) or _EMAIL.search(raw_body):
        probs.append("a link or e-mail address")
    if re.search(r"[—–]", raw_body):
        probs.append("em-dash")
    if not _GREETING.match(raw_body or ""):
        probs.append("no greeting ('Hi <name>,' or 'Hi there,')")
    n = sentences_above_signoff(raw_body)
    if n > 4:
        probs.append(f"{n} sentences (max 4)")
    if word_count(raw_body) > 150:
        probs.append(f"{word_count(raw_body)} words (max 150)")
    if track == "buyer_partner":
        if not unlocked and (an._ADDRESS.search(raw_body) or (street and street.lower() in raw_body.lower())):
            probs.append("a street address to a buyer")
        if re.search(r"(?i)\bassign\w*", raw_body):
            probs.append("assignment wording to a buyer")
        if _BUYER_POF_ASK.search(raw_body or ""):
            probs.append("demands POF before sending promised deal details")
        if re.search(r"(?i)\boff[- ]market\b", raw_body or "") and deal and (
                deal.get("mls_id") or deal.get("mls_number")
                or _RETAIL_TURNKEY.search(str(deal.get("description") or "") + " " + str((deal.get("facts") or {}).get("systems_condition") or ""))):
            probs.append("pitches MLS/retail listing as off-market")
    return (not probs, "V9", "; ".join(probs[:5]))


V10_CLAIMS = re.compile(
    r"(?i)proof of funds (?:is )?attached|funds (?:are )?(?:ready|available|in (?:the )?bank)|cash (?:in|on) hand|cash buyer|pre-?approved|my (?:lender|partners?|team|crew|investors|buyers? list)|"
    r"our (?:team|crew|investors|buyers)|\bi accept\b|(?<!non-)(?<!non )\bbinding\b|under contract with (?:me|us)|contract (?:is )?attached|(?:come|stop) by|drive by|in person|"
    r"(?:calling|call) you (?:right )?now|licensed (?:agent|broker|realtor)|referral fee|commission split|guarantee.{0,12}clos")


def _has_term(term, value):
    return bool(re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", value, re.I))


def grounding(body, sources):
    evidence = " ".join(str(part) for part in sources)
    # The sender identity and the ordinary industry name are not a claim about probate.
    body = re.sub(r"\breal estate\b", "", body, flags=re.I)
    missing = [term for term in GROUNDING_TERMS if _has_term(term, body) and not _has_term(term, evidence)]
    return not missing, "GROUNDING", "unsupported property terms: " + ", ".join(missing) if missing else ""


def v10_claims(body: str) -> Gate:
    """The spec's forbidden-claim regex ('non-binding' is the one allowed use of the word: the disclosure itself)."""
    m = V10_CLAIMS.search(body or "")
    return (m is None, "V10", f"forbidden claim: {m.group(0)!r}" if m else "")


_ASSIGN_WORDS = re.compile(r"(?i)\b(?:assign\w*|wholesal\w*|double[- ]?clos\w*)\b")


_ASKS_WHO = re.compile(r"(?i)\bwho are you\b|\bare you (?:a|an|the)\s+(?:wholesaler|agent|realtor|broker|buyer|investor|flipper)\b|\bwhat do you do\b|\bflip\w*|\bend[- ]buyer\b|\bassignable\b")


def v10_assignment(body: str, their_text: str, decision: dict[str, Any] | None = None) -> Gate:
    """Assignment / wholesale wording only in answer to the other side, judged from THEIR words (never from the model's own claim about its intent): they used the words or asked who we are."""
    if not _ASSIGN_WORDS.search(body or ""):
        return True, "V10", ""
    if _ASSIGN_WORDS.search(their_text or "") or an._NO_ASSIGN.search(their_text or "") or _ASKS_WHO.search(their_text or ""):
        return True, "V10", ""
    return False, "V10", "assignment / wholesale wording the other side never raised"


def v10_self_check(decision: dict[str, Any]) -> Gate:
    """The model's own audit flags: a reply that says it claims funds / a partner / a team, or promises a visit, call or contract, is not sent."""
    sc = decision["self_check"]
    if sc["claims_funds_partner_or_team"]:
        return False, "V10", "the model's self-check says the draft claims funds, a partner or a team"
    if sc["promises_visit_call_or_contract"]:
        return False, "V10", "the model's self-check says the draft promises a visit, a call or a contract"
    return True, "V10", ""


def v11_recipient(inb: an.Inbound, rec: dict[str, Any] | None, st_main: dict[str, Any], decision_track: str, rec_track: str) -> Gate:
    """Only the person who wrote (inb.sender) or someone we wrote to in this thread; a partner memo never lands in an agent thread and an agent e-mail never in a partner's."""
    if rec is None:
        return False, "V11", "no record of ours matches this sender: replies go only to known recipients"
    if an.stopped(st_main, inb.sender):
        return False, "V11", "the address is on the do-not-contact list"
    if (decision_track == "buyer_partner") != (rec_track == "buyer_partner"):
        return False, "V11", f"the model read this as {decision_track} but the record is {rec_track}"
    return True, "V11", ""


def v12_pace(st: dict[str, Any], key: str, now: datetime, *, live_session: bool = False) -> Gate:
    """At most 4 autonomous e-mails per thread in all, and one per 4 hours (bypassed in active LIVE_SESSION)."""
    n = int((st.get("ai_turns") or {}).get(key) or 0)
    if n >= MAX_AUTO_TURNS_PER_THREAD:
        return False, "V12", f"{MAX_AUTO_TURNS_PER_THREAD} autonomous e-mails already went out on this thread"
    if live_session and LIVE_SESSION_MODE:
        return True, "V12", ""
    last = _na().parse_iso((st.get("ai_last_send") or {}).get(key))
    if last is not None and (now.astimezone(timezone.utc) - last).total_seconds() < MIN_HOURS_BETWEEN_AUTO_SENDS * 3600:
        return False, "V12", f"less than {MIN_HOURS_BETWEEN_AUTO_SENDS} hours since the last autonomous e-mail on this thread"
    return True, "V12", ""


def v13_budget(now: datetime | None = None, *, reserve_usd: float = 0.08) -> Gate:
    """The shared ledger's caps ($5.50 / $3.25 in sprint mode; paced daily_cap_usd in cycle mode so negotiator isn't phantom-throttled)."""
    rep = ac.budget_report(now)
    if rep["sprint_usd"] + reserve_usd > rep["sprint_cap_usd"]:
        return False, "V13", "the sprint cap is reached"
    if rep["today_usd"] + reserve_usd > rep["daily_cap_usd"]:
        return False, "V13", "the daily API cap is reached"
    if ac.budget_mode() == "sprint" and rep["groups_today"].get("negotiator", 0) + reserve_usd > ac.GROUP_DAILY_CAPS["negotiator"]:
        return False, "V13", "the negotiator's daily share is used up"
    return True, "V13", ""


def log_path() -> Path:
    return an.drops() / "negotiator_llm_log.jsonl"


def v14_log(entry: dict[str, Any]) -> Gate:
    """One JSON line per model call: the decision, the facts hash, the rendered body, every gate result, usage and cost. Never the API key."""
    try:
        na = _na()
        line = json.dumps(entry, ensure_ascii=False, default=str)
        line = ac.redact(line)
        with na.file_lock("llm_log"):
            path = log_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        return True, "V14", ""
    except Exception as exc:                                           # noqa: BLE001 - a log failure never stops the safety path
        return False, "V14", f"log write failed ({type(exc).__name__})"


# -- rendering: code fills every placeholder after validation ---------------------------------------------------------------------------
def placeholder_values(facts: dict[str, Any], derived: Derived, ls: dict[str, Any]) -> dict[str, str]:
    lad = derived.ladder
    vals = {"{CLOSE_DAYS}": facts["copy"]["close_days_text"]}
    if lad.numbers_allowed:
        lo, hi = arv_range(lad)
        vals.update({"{OPENING}": money(lad.opening), "{CEILING}": money(lad.ceiling), "{ARV_LOW}": money(lo), "{ARV_HIGH}": money(hi), "{REHAB}": money(floor_to(lad.rehab + 4_999, 5_000))})
    if ls["numbers_sent"]:
        vals["{RESTATE_LAST}"] = money(ls["numbers_sent"][-1])
    if derived.their_number:
        vals["{THEIR_NUMBER}"] = money(derived.their_number)
    for cmp_ in facts.get("comps") or []:
        vals[cmp_["placeholder"]] = f"{money(cmp_['price'])} ({cmp_['sold']})" if cmp_.get("sold") else money(cmp_["price"])
    return vals


_REP_RE = re.compile(r"(?i)\bbuyers?['’]?s?[ -]agent\b|\bagent for (?:the )?buyer\b|\brepresent(?:ed|ation|ing)\b|\b(?:are you|you are|you['’]re) (?:an? |the )?(?:real ?tor|agent|broker)\b|"
                     r"\bwork(?:ing)? with (?:an? )?(?:agent|realtor)\b|\byour own agent\b")


def ensure_required_lines(text: str, new_message: str, facts: dict[str, Any]) -> tuple[str, list[str]]:
    """When they raise representation (a buyer's agent, "are you an agent") the approved unrepresented-buyer line must be in the answer: appended verbatim when the model left it out."""
    added: list[str] = []
    line = facts["copy"]["unrepresented_line"]
    if facts["track"] == "seller_agent" and _REP_RE.search(new_message or "") and "unrepresented" not in text.lower():
        text = f"{text}\n\n{line}"
        added.append("unrepresented_line")
    return text, added


def render(decision: dict[str, Any], vals: dict[str, str]) -> tuple[str, list[int]]:
    """The body with every placeholder replaced by CODE's value, plus the non-binding sentence when it states one of OUR numbers. Returns (text, our numbers stated)."""
    body = decision["reply"]["body"].strip()
    ours: list[int] = []
    for ph in ("{OPENING}", "{CEILING}", "{RESTATE_LAST}"):
        if ph in body and ph in vals:
            ours.append(int(re.sub(r"\D", "", vals[ph])))
    out = split_greeting(_PH.sub(lambda m: vals.get(m.group(0), m.group(0)), body))
    if ours:
        out = f"{out}\n\n{NON_BINDING}"
    return out, ours


@dataclass
class Validation:
    gates: list[dict[str, str]] = field(default_factory=list)
    failed: list[dict[str, str]] = field(default_factory=list)
    rendered: str = ""
    numbers: list[int] = field(default_factory=list)
    derived: Derived | None = None
    final_text: str = ""
    appended: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failed


def _record(v: Validation, gate: Gate) -> bool:
    ok, code, detail = gate
    row = {"code": code, "ok": ok, "detail": detail}
    v.gates.append(row)
    if not ok:
        v.failed.append(row)
    return ok


def validate(decision: Any, facts: dict[str, Any], new_message: str, *, c: Ctx, derived_inputs: dict[str, Any] | None = None) -> Validation:
    """The whole pipeline (spec section 8) in order. V1 failing stops it (the other validators read the structure); every other gate runs so the log shows all of them."""
    v = Validation()
    if not _record(v, v1_schema(decision)):
        return v
    action = decision["decision"]["action"]
    _record(v, v2_action(decision, facts))
    _record(v, v3_confidence(decision))
    ls = thread_ladder(c.st, c.key, c.item)
    inputs = derived_inputs or ladder_inputs(c.item, c.state)
    v6 = v6_their_number(decision, new_message, _num(c.item.get("ask")))
    _record(v, v6)
    v.derived = derived = rederive(decision, inputs, ls) if v6[0] else Derived(price_ladder(inputs))
    from engine.outreach_policy import clean
    body = decision["reply"]["body"] = clean(decision["reply"]["body"])
    sends = action in REPLY_ACTIONS
    if sends:
        if _MEDIA_RECEIPT.search(body) and not _has_property_materials(c.inb, new_message):
            _record(v, (False, "MEDIA_RECEIPT", "the latest reply contains no property materials"))
        _record(v, grounding(body, [new_message, *(m.get("text", "") for m in c.history), *c.evidence, facts]))
        if c.track != "buyer_partner":
            _record(v, v4_number_firewall(body, house_number_=facts["property"]["house_number"]))
        from engine import deal_ledger
        if deal_ledger.repeated_question(body,facts.get("answered_facts",{})):
            _record(v,(False,"V9","question already answered in this thread"))
        _record(v, v5_placeholders(decision, facts, their_verified=bool(v6[0] and derived.their_number)))
    _record(v, v7_ladder(decision, derived, ls))
    if sends and not any(g["code"] in ("V2", "V4", "V5", "V6", "V7") for g in v.failed):
        vals = placeholder_values(facts, derived, ls)
        v.rendered, v.numbers = render(decision, vals)
        v.rendered, v.appended = ensure_required_lines(v.rendered, new_message, facts)
        acct = c.io.account(c.inb.mailbox)
        v.final_text = an.with_footer(v.rendered, state=c.state, account=acct)
        _record(v, v8_state_gate(v.final_text, c.state, c.rec, c.item, c.track, action=action, priced="$" in v.rendered, si=None))
        _record(v, v9_copy(body, v.final_text, track=c.track, street=c.street, deal=c.deal or c.rec))
        if c.track == "buyer_partner":
            from engine.outreach_policy import anti_circumvention_guard
            try:
                anti_circumvention_guard(body, c.deal or c.rec, {})
            except ValueError:
                _record(v, (False, "BUYER_PRIVACY", "protected listing identity"))
            if re.search(r"\b(?:MLS|listing)\s*(?:#|id|number)\b", body, re.I):
                _record(v, (False, "BUYER_PRIVACY", "protected listing identifier"))
        _record(v, v10_claims(body))
        _record(v, v10_claims(re.sub(re.escape(NON_BINDING), "", v.rendered)))
        _record(v, v10_assignment(body, new_message, decision))
        _record(v, v10_self_check(decision))
    else:
        _record(v, v8_state_gate("", c.state, c.rec, c.item, c.track, action=action, si=None))
    _record(v, v11_recipient(c.inb, c.rec, c.st_main, decision["track"], "buyer_partner" if (c.rec.get("track") == "partner") else "seller_agent"))
    if sends:
        _record(v, (True, "V12", "") if c.mode in LIVE_MODES else v12_pace(c.st, c.key, c.now, live_session=_is_live_email_session(c.history, c.inb.date, st=c.st, key=c.key)))
    return v


# -- escalation packets (spec section 9): mailed to the primary mailbox as internal self-mail --------------------------------------------
def top_buyers(partners: list[dict[str, Any]] | None, state: str, city: str, zip_: str, n: int = 3) -> list[str]:
    """Up to n named buyers on file for the state, the market that matches the city first. Names and companies only."""
    rows = []
    for p in partners or []:
        if str(p.get("state") or "").upper() != state.upper() or not str(p.get("contact_name") or "").strip():
            continue
        if p.get("dead_at") or p.get("do_not_contact") or p.get("status") in ("dead", "bounced"):
            continue
        market = str(p.get("market") or "").lower()
        local = 1 if (city and (market in city.lower() or city.lower() in market) and market) else 0
        fit = float(((p.get("evidence") or {}).get("fit_score")) or 0)
        rows.append((local, fit, f"{p['contact_name'].strip()}, {str(p.get('company') or '').strip() or 'no company on file'} ({p.get('market') or state})"))
    rows.sort(key=lambda r: (-r[0], -r[1]))
    return [r[2] for r in rows[:n]]


def phone_in(text: str, item: dict[str, Any]) -> str:
    m = an._PHONE.search(text or "")
    if m:
        return m.group(0).strip()
    return str(((item.get("sniper") or {}).get("agent_phone")) or item.get("agent_phone") or "").strip()


def dnc_note(phone: str, st_main: dict[str, Any] | None = None) -> str:
    if not phone:
        return "no phone found"
    digits = re.sub(r"\D", "", phone)[-10:]
    try:
        entries = [*_na().load_dnc(), *((st_main or {}).get("do_not_contact") or [])]
        listed = {re.sub(r"\D", "", str(e))[-10:] for e in entries if re.sub(r"\D", "", str(e))}
    except Exception:                                                  # noqa: BLE001
        listed = set()
    return "ON YOUR DO-NOT-CONTACT LIST: do not call" if digits in listed else "not on the internal do-not-contact list (still honor a stop request; check the FTC list)"


def mi_status_line(state: str) -> str | None:
    if state.upper() != "MI":
        return None
    cap = state_info("MI").get("deal_cap") or {}
    return (f"MI counter: {cap.get('used', '?')} of {cap.get('operating_max', '?')} principal deals used in 12 months, {cap.get('remaining', '?')} left. Record it when signed: "
            ".venv/bin/python -m engine.mi_deal_counter --record \"<short label>\" --kind assignment|double_close|purchase")


def _contract_packet_lines(c: Ctx, price: int | None, derived: Derived, facts: dict[str, Any]) -> list[str]:
    """Build the contract + statutory-disclosure packet (scripts/contract_packet_builder.py) the second a price inside the ceiling is agreed, and return its short summary for the
    e-mail. Drafts only: nothing is signed or sent. Any failure here is a line in the e-mail, never a stopped alert."""
    if not price:
        return ["PACKET: no agreed price was stated, so none was built."]
    try:
        import sys as _sys
        _scripts = str(Path(__file__).resolve().parent.parent / "scripts")
        if _scripts not in _sys.path:
            _sys.path.insert(0, _scripts)
        import contract_packet_builder as cpb
        lad, item = derived.ladder, c.item
        inp = cpb.inputs_from_item(item, int(price), c.state)
        inp.deal_id = str(item.get("id") or c.key)
        inp.street, inp.city, inp.zip_ = c.street, str(item.get("city") or c.rec.get("city") or ""), str(item.get("zip") or c.rec.get("zip") or "")
        if lad.numbers_allowed:
            inp.ask, inp.arv, inp.rehab, inp.buyer_max, inp.ceiling = int(lad.ask or 0) or inp.ask, int(lad.arv), int(lad.rehab), int(lad.buyer_max), int(lad.ceiling)
        inp.owner_occupied = owner_occupied(item)
        inp.partners = list(c.partners or [])
        inp.agent_name = c.inb.sender_name or inp.agent_name
        mi = mi_status_line(c.state)
        inp.mi_counter = mi or ""
        res = cpb.build_packet(inp)
        return list(res["summary"])
    except Exception as exc:                                           # noqa: BLE001 - the alert always goes out
        return [f"PACKET NOT BUILT ({type(exc).__name__}): write the agreement by hand from the terms above."]


def packet_ready_to_sign(c: Ctx, decision: dict[str, Any], derived: Derived, facts: dict[str, Any]) -> tuple[str, str]:
    item, lad = c.item, derived.ladder
    price = derived.their_price
    from engine import money_safety                                    # v5.8: the EMD cap and the no-assignment flag
    emd = money_safety.record_acceptance(hashlib.sha1(c.key.encode()).hexdigest()[:20], price, c.now,
                                         label=f"{c.street} {c.state}".strip(), state=c.state) if price else None
    no_assign = money_safety.forbids_assignment(c.core)
    subject = f"[READY-TO-SIGN] {c.street}, {item.get('city') or c.rec.get('city') or ''} {c.state}: {money(price) if price else '?'} ({c.inb.mailbox})"[:170]
    fee = money(lad.buyer_max - price) if (price and lad.numbers_allowed) else "unknown (no verified ARV / rehab)"
    comps = "; ".join(f"{x['street'] or 'comp'} {money(x['price'])} ({x['sold']}, {x.get('distance_mi')} mi)" for x in facts.get("comps") or []) or "none on file"
    lines = [f"THEIR EXACT WORDS ({c.inb.sender_name or c.inb.sender}):", c.core[:900], "",
             f"PRICE: {money(price) if price else 'not stated'}" + (f" (a net of {money(derived.their_number)} grossed up for {c.state} seller costs)" if derived.their_kind == "seller_net" and derived.their_number else ""),
             f"ASK: {money(lad.ask) if lad.ask else item.get('ask') or '?'}   ARV: {money(lad.arv) if lad.arv else 'unverified'}   REHAB: {money(lad.rehab) if lad.numbers_allowed else 'unknown'}   BUYER MAX: {money(lad.buyer_max) if lad.numbers_allowed else 'unknown'}",
             f"COMPS USED: {comps}", f"FEE IF ASSIGNED AT BUYER MAX: {fee}", f"TERMS TO WRITE: {_terms_to_write(emd)}", "", "STATE PACKET:"]
    if c.state in STATE_PACKET:
        lines.append(STATE_PACKET[c.state])
    mi = mi_status_line(c.state)
    if mi:
        lines.append(mi)
    if c.state not in STATE_PACKET and not mi:
        lines.append(f"{c.state}: no extra statutory packet line on file; confirm with your attorney.")
    buyers = top_buyers(c.partners, c.state, str(item.get("city") or c.rec.get("city") or ""), str(item.get("zip") or ""))
    lines += ["", *_contract_packet_lines(c, price, derived, facts)]
    lines += ["", "TOP BUYERS ON FILE: " + ("; ".join(buyers) if buyers else "none on file for this ZIP"), "",
              "[APPROVE-CONTRACT] Final human approval required ONLY before binding PSA execution or EMD wire.",
              *(["DOUBLE CLOSE ONLY: their words forbid assignment. Do not assign this contract; nothing will be auto-sent.", ""] if no_assign else []),
              "ONE-TAP HOLDING REPLY (optional, non-binding; nothing was sent):",
              HOLDING_REPLY + (" " + money_safety.EMD_DEFERRED if emd and emd.get("deferred") else ""), "",
              f"Reasoning (AI): {decision['decision']['reasoning_short']}", "The AI has stopped on this thread: it is yours now. Nothing binding was sent."]
    body = "\n".join(lines)
    ok, _c, detail = v8_packet(c.state, body)
    if not ok:
        body += f"\n\nPACKET CHECK FAILED: {detail}"
    return subject, body


def walkthrough_policy_line(c: "Ctx") -> str:
    from engine import walkthrough_policy
    known = {k for k, v in ((c.deal or {}).get("facts") or {}).items() if v}
    return walkthrough_policy.line({**(c.deal or {}), **(c.item or {})}, known=known,
                                   already=" ".join(h.get("text", "") for h in (c.history or []) if h.get("from") == "operator"))


def call_lines(c: Ctx, first: str) -> list[str]:
    return [f"1. Open: \"Hi {first}, this is Maharsh Khatri. I e-mailed you about {c.street}. I'm a private investor buying as a principal, not a licensed agent. Do you have two minutes?\"",
            "2. Ask what is driving the call: the number, a question, or access. Listen first and write it down.",
            ("3. Condition and access: vacant or occupied, and what the listing photos don't show: roof, furnace and water heater ages, foundation, "
             "plumbing, electrical; the seller's motivation, timeline and any offers so far (never a live walkthrough or FaceTime)."
             if listing_media.listing_has_photos(c.item, c.deal, c.rec) else
             "3. Condition and access: vacant or occupied, and a short recorded phone video of each room and the systems (never a live walkthrough or FaceTime)."),
            ("4. Number: do not state one. Say: \"I'll send my written, non-binding number today once I have those details.\""
             if listing_media.listing_has_photos(c.item, c.deal, c.rec) else
             "4. Number: do not state one. Say: \"I'll send my written, non-binding number today after the video.\""),
            "5. Close: thank them, confirm the best e-mail, and say the written offer follows subject to a written purchase agreement, inspection and review."]


HIGH_SPREAD = 10_000          # buyer max minus their number (else 90% of the ask): worth a phone push when they insist on a call


def high_spread(derived: Any) -> bool:
    ladder = getattr(derived, "ladder", None)
    if ladder is None or not getattr(ladder, "buyer_max", 0):
        return False
    price = getattr(derived, "their_price", None) or 0.9 * float(getattr(ladder, "ask", 0) or 0)
    return bool(price) and float(ladder.buyer_max) - float(price) >= HIGH_SPREAD


def packet_call_required(c: Ctx, decision: dict[str, Any]) -> tuple[str, str]:
    phone = phone_in(c.inb.text, c.item)
    first = an.first_name(c.inb.sender_name or c.rec.get("agent_name") or "")
    why = "; ".join(decision["read"]["questions_asked"][:2]) or decision["decision"]["reasoning_short"]
    subject = f"[CALL-REQUIRED] {c.street}: {why[:80]}"[:170]
    lines = [f"WHY: {why}", f"AGENT: {c.inb.sender_name or '?'}   PHONE: {phone or 'none found'}   DNC CHECK: {dnc_note(phone, c.st_main)}", "", "CALL SCRIPT (5 lines):", *call_lines(c, first), "",
             "THEIR WORDS:", c.core[:900], "", f"Mailbox {c.inb.mailbox}, state {c.state}. No phone number was put in any reply. The AI has stopped on this thread."]
    return subject, "\n".join(lines)


def packet_thin_deal(c: Ctx, derived: Derived) -> tuple[str, str]:
    lad = derived.ladder
    price = derived.their_price or 0
    fee = lad.buyer_max - price
    subject = f"[THIN-DEAL] {c.street}: their {money(derived.their_number or 0)} (price-equivalent {money(price)}) vs ceiling {money(lad.ceiling)}; fee {money(fee)} if a buyer pays {money(lad.buyer_max)}"[:170]
    body = "\n".join([f"Their figure: {money(derived.their_number or 0)} ({derived.their_kind}); price-equivalent {money(price)}. Ceiling {money(lad.ceiling)}, buyer max {money(lad.buyer_max)}.",
                      f"If a buyer pays {money(lad.buyer_max)} the fee at their price is {money(fee)}. Best and final was already sent; nothing more goes by itself.", "", "THEIR WORDS:", c.core[:900]])
    return subject, body


def packet_review(c: Ctx, decision: dict[str, Any] | None, v: Validation | None, why: str, draft: str, approval_id: int | None) -> tuple[str, str]:
    subject = f"[REVIEW] {c.street}: {why[:90]}"[:170]
    gates = "; ".join(f"{g['code']}: {g['detail'] or 'failed'}" for g in (v.failed if v else [])) or why
    lines = [f"WHY IT STOPPED: {gates}", "", "DRAFT (nothing was sent):", draft or "(no draft)", "", "THEIR WORDS:", c.core[:700]]
    if decision:
        lines += ["", "DECISION JSON:", json.dumps(decision, indent=1, ensure_ascii=False)[:3500]]
    return subject, "\n".join(lines)


# -- state: events, approvals, thread bookkeeping -----------------------------------------------------------------------------------
def log_event(st: dict[str, Any], now: datetime, rec: dict[str, Any] | None, inb: an.Inbound, intent: str, action: str, *, numbers: list[int] | None = None, note: str = "") -> None:
    ev = st.setdefault("ai_events", [])
    ev.append({"ts": _na().utc_iso(now), "day": ac.et_day(now), "street": (rec or {}).get("street") or "", "mailbox": inb.mailbox, "intent": intent, "action": action,
               "numbers": [int(n) for n in (numbers or [])], "note": note[:160]})
    st["ai_events"] = ev[-400:]
    _telemetry_event(now, rec, inb, intent, action, numbers or [], note)


_AI_EVENT_TYPE = {"ready_to_sign": "ready_to_sign", "call_required": "escalation", "thin_deal": "escalation", "review": "escalation", "stopped": "opt_out"}


def _telemetry_event(now: datetime, rec: dict[str, Any] | None, inb: an.Inbound, intent: str, action: str, numbers: list[int], note: str) -> None:
    """The AI engine's decisions into the immutable ledger: the inbound reply (once per Message-ID), escalations / READY-TO-SIGN / a stop, and a written number."""
    na = _na()
    street = (rec or {}).get("street") or ""
    base = {"event_ts": now, "thread_key": tm.thread_key(na.normalize_street(street), (rec or {}).get("canonical_property_id")), "mailbox_id": inb.mailbox, "state": (rec or {}).get("state"), "channel": "email",
            "distress_segment": ("buyer" if (rec or {}).get("track") == "partner" else None)}
    mk = tm.mid_key(inb.message_id) or f"u{inb.mailbox}{inb.uid}"
    tm.record("reply", detail=f"ai_intent={intent}"[:100], dedupe=f"reply:{mk}", **{**base, "event_ts": inb.date or now})
    kind = _AI_EVENT_TYPE.get(action)
    if kind:
        tm.record(kind, detail=f"ai:{action}:{intent}"[:120], dedupe=f"ai:{mk}:{action}", **base)
    elif action == "sent" and numbers:                                  # a number we put in writing (opening, best and final, restated)
        tm.record("offer", detail=f"ai:{note}"[:120], dedupe=f"offer:{mk}:{note}", **base)


def to_approval(inb: an.Inbound, verdict: an.Verdict, rec: dict[str, Any] | None, *, io: Any, now: datetime, why: str, st: dict[str, Any], intent: str = "", body_core: str | None = None,
                extra: dict[str, Any] | None = None, notify: bool = True, scenario: str | None = None, kind: str | None = None) -> dict[str, Any]:
    reasons = [*verdict.reasons, why]
    item = an.queue_for_approval(inb, an.Verdict(verdict.scenario if verdict.scenario not in ("AUTO_QUAL", "COURTESY_CLOSE") else "AMBIGUOUS", False, list(dict.fromkeys(reasons)), verdict.core), rec, io=io, now=now,
                                 mode="iron", state=(rec or {}).get("state"), body_core=body_core, extra=extra, notify=notify, scenario=scenario, kind=kind)
    log_event(st, now, rec, inb, intent or verdict.scenario, "reply_cancelled", note=why)
    return item


def row_exists(inb: an.Inbound) -> bool:
    """An approvals row (pending or sent) already holds this message: the dedup key of the one-packet-one-row rule."""
    return bool(inb.message_id) and any(i.get("message_id") == inb.message_id and i.get("status") in ("pending", "sent") for i in an.load_approvals()["items"])


ANSWER_FIRST = True          # v6.8: the deterministic draft answers their direct question first (fixtures before v6.8 pin it off)


def answer_first(core: str, inbound: str, scenario: str = "") -> str:
    """v6.8: put the answer to their direct question (name / e-mail / buying entity, "do you have an agent?") right after the greeting.
    A draft that only said "let me read it and get back to you" becomes the answer itself."""
    from engine import text_rules
    if not ANSWER_FIRST or not core.strip():
        return core
    direct = text_rules.direct_answers(an.core_text(inbound or ""), email=True)
    if not direct:
        return core
    answer = " ".join(direct)
    m = re.match(r"(\s*(?:hi|hello|hey)\b[^\n]{0,60}\n\n)", core, re.I)
    head, rest = (m.group(1), core[m.end():]) if m else ("", core)
    if scenario == "AMBIGUOUS" or "Let me read it carefully" in rest:
        rest = ""
    return f"{head}{answer}" + (f" {rest.lstrip()}" if rest.strip() else "")


def fallback_core(c: Ctx, verdict: an.Verdict) -> str:
    """The deterministic draft for the verdict's scenario ("" for an opt-out or a courtesy close: nothing to say)."""
    core = an.compose(verdict.scenario, state=c.state, first=an.first_name(c.inb.sender_name or c.rec.get("agent_name") or ""), street=c.street)
    return answer_first(core, c.inb.text, verdict.scenario)


def decision_summary(decision: Any, v: Validation | None) -> str:
    if not isinstance(decision, dict):
        return "no usable decision"
    d, r = decision.get("decision") or {}, decision.get("read") or {}
    bits = [f"{d.get('action')} {d.get('escalation_tag')}", f"confidence {d.get('confidence')}", f"intent {r.get('primary_intent')}", f"tone {r.get('tone')}"]
    if r.get("their_number") is not None:
        bits.append(f"their number {r.get('their_number')} ({r.get('their_number_kind')})")
    if v is not None and v.failed:
        bits.append("failed " + ",".join(g["code"] for g in v.failed))
    return (", ".join(bits) + ": " + str(d.get("reasoning_short") or ""))[:300]


def approval_footer(item: dict[str, Any]) -> list[str]:
    i = item.get("id")
    if not i:
        return []
    if item.get("kind") == "escalation":
        return ["", f"Approvals row #{i} (kind escalation, nothing to send): acknowledge it with .venv/bin/python scripts/mail_hub.py --approvals reject {i}"]
    if (item.get("body") or "").strip():
        return ["", f"Approvals row #{i} holds a deterministic draft:", f"Send it: .venv/bin/python scripts/mail_hub.py --approvals send {i}", f"Edit it: .venv/bin/python scripts/mail_hub.py --approvals edit {i} --body-file <file>",
                f"Reject it: .venv/bin/python scripts/mail_hub.py --approvals reject {i}"]
    return ["", f"Approvals row #{i} has NO draft (nothing safe to say automatically): write one with .venv/bin/python scripts/mail_hub.py --approvals edit {i} --body-file <file>, then --approvals send {i}; or reject it: --approvals reject {i}"]



def _negotiating_not_a_stop(text: str) -> bool:
    """v6.7: their message declines a negotiation move ("not interested in discounting too much") and holds no real opt-out, stop
    request or hostility: never a do-not-contact."""
    from core import opt_out as oo
    from engine.deal_ledger import HOSTILE
    t = text or ""
    if not oo.negotiation_ni(t):
        return False
    s = oo.scrub(t)
    na = _na()
    if na.is_opt_out(s) or na.is_hard_stop(s) or HOSTILE.search(s) or oo.real_not_interested(t):
        return False
    return True

def record_escalation(c: Ctx, verdict: an.Verdict, *, tag: str, subject: str, packet: str, decision: Any, v: Validation | None, why: str, intent: str,
                      draft_core: str | None = None) -> dict[str, Any] | None:
    """ONE packet e-mail + ONE approvals row per message (dedup by message id; the packet e-mail is the only alert, the row is not alerted separately).
    REVIEW rows (scenario REVIEW, kind review) carry the deterministic fallback draft when one exists, else an empty draft the operator can edit; READY-TO-SIGN / CALL-REQUIRED /
    THIN-DEAL rows (kind escalation) carry no draft and `--approvals reject` acknowledges them."""
    if row_exists(c.inb):
        log_event(c.st, c.now, c.rec, c.inb, intent, "escalation_deduped", note=tag)
        return None
    review = tag == "REVIEW"
    core = (draft_core if draft_core is not None else fallback_core(c, verdict)) if review else ""
    extra = {"tag": tag, "action": (decision.get("decision") or {}).get("action") if isinstance(decision, dict) else "", "decision": decision_summary(decision, v)}
    item = to_approval(c.inb, verdict, c.rec, io=c.io, now=c.now, why=f"{tag}: {why}"[:300], st=c.st, intent=intent, body_core=core, extra=extra, notify=False,
                       scenario="REVIEW" if review else tag, kind="review" if review else "escalation")
    alert_operator(c.io, subject, packet + "\n".join(["", *approval_footer(item)]))
    return item


def alert_operator(io: Any, subject: str, body: str) -> None:
    try:
        io.mail_self(subject, body)
    except Exception:                                                  # noqa: BLE001 - an alert that cannot be mailed never undoes the safe state
        pass


def mark_human_only(st: dict[str, Any], key: str, now: datetime) -> None:
    st.setdefault("ai_human_only", {})[key] = _na().utc_iso(now)


# v8.2.10 (2026-12-18, 2229 Hamilton): a manual takeover held only outside the live modes, so in priced_live the engine still answered a
# taken-over thread by itself (a buyer packet went at 1:07 PM ET). A takeover now holds in every mode: the thread key, the street or the
# canonical property id in ai_human_only sends the message to the approval queue and cancels any reply already scheduled.
HUMAN_ONLY_ALL_MODES = True


def human_only_hit(st: dict[str, Any], key: str, rec: dict[str, Any] | None = None, street: str = "") -> str:
    held = st.get("ai_human_only") or {}
    if not held:
        return ""
    rec = rec or {}
    na = _na()
    street = street or str(rec.get("street") or "")
    for cand in (key, na.normalize_street(street) if street else "", str(rec.get("canonical_property_id") or "")):
        if cand and cand in held:
            return cand
    return ""


def warn_budget_once(io: Any, st: dict[str, Any], now: datetime, exc: ac.ApiError) -> None:
    day = ac.et_day(now)
    if (exc.kind in ("daily_cap", "group_cap", "sprint_cap", "expired", "no_key") or exc.status in (401, 402, 403)) and st.get("ai_warn_day") != day:
        st["ai_warn_day"] = day
        alert_operator(io, "[SYSTEM-CRITICAL] Negotiator API unavailable", f"Automated replies are using grounded local rules ({exc.kind}).\n{ac.redact(str(exc))[:200]}")


# -- auto or approval ------------------------------------------------------------------------------------------------------------------
def auto_decision(mode: str, state: str, item: dict[str, Any], priced: bool) -> tuple[bool, str]:
    """May this reply go out by itself? shadow / off: never. priced_live: full autonomy in all legal non-barred states."""
    if mode not in ("price_free_live", "priced_live"):
        return False, f"llm_mode is {mode}: the draft waits for the operator"
    st = (state or "").strip().upper()
    if not st and str(item.get("track") or "") == "partner":
        return (True, "") if not priced or mode == "priced_live" else (False, "partner priced reply requires priced_live")
    si = state_info(st, item) if st else {"blocked": True, "price_free_only": True}
    cleared = st in CLEARANCE_STATES and item.get("attorney_cleared") is True
    in_known = st in PRICED_AUTO_STATES or st in PRICE_FREE_AUTO_STATES or cleared
    if si.get("blocked") or (not in_known and mode != "priced_live"):
        return False, f"{st or 'unknown state'} is not on the automatic list"
    if st in CLEARANCE_STATES and not cleared:
        return False, f"{st} requires attorney_cleared: true"
    if priced:
        if mode != "priced_live":
            return False, "a number goes out by itself only in priced_live mode"
        if si.get("price_free_only") or (st not in PRICED_AUTO_STATES and si.get("price_free_only") is True):
            return False, f"{st} allows price-free replies only"
    return True, ""


def _schedule(st: dict[str, Any], key: str, c: Ctx, body: str, raw_body: str, numbers: list[int], action: str, intent: str, rng: random.Random, *, allow_phone: bool = False, live_session: bool = False) -> None:
    na = _na()
    inb, rec = c.inb, c.rec
    if live_session and LIVE_SESSION_MODE:
        delay = rng.uniform(*LIVE_SESSION_DELAY_SECONDS) / 60.0
    else:
        delay = rng.uniform(*DELAY_MINUTES)
    st.setdefault("ai_pending", {})[key] = {
        "mailbox": inb.mailbox, "folder": inb.folder, "uid": inb.uid, "message_id": inb.message_id, "from": inb.sender, "from_name": inb.sender_name, "subject": inb.subject,
        "date": inb.date.isoformat(), "references": inb.references, "in_reply_to": inb.in_reply_to, "street": (rec or {}).get("street"), "body": body, "raw_body": raw_body, "numbers": [int(n) for n in numbers],
        "action": action, "intent": intent, "allow_phone": bool(allow_phone), "cleared": c.item.get("attorney_cleared") is True, "send_after": na.utc_iso(c.now + timedelta(minutes=delay)), "tries": 0, "text": c.core[:400]}


def _schedule_backup(st: dict[str, Any], key: str, inb: an.Inbound, rec: dict[str, Any] | None, now: datetime) -> None:
    na = _na()
    due = (now.astimezone(an._et(now).tzinfo) + timedelta(days=BACKUP_DAYS)).replace(hour=BACKUP_AT[0], minute=BACKUP_AT[1], second=0, microsecond=0)
    fu = st.setdefault("ai_followups", {})
    if key in fu:
        return
    fu[key] = {"kind": "backup_checkin", "due": na.utc_iso(due), "mailbox": inb.mailbox, "folder": inb.folder, "uid": inb.uid, "message_id": inb.message_id, "from": inb.sender,
               "from_name": inb.sender_name, "subject": inb.subject, "date": inb.date.isoformat(), "references": inb.references, "street": (rec or {}).get("street"), "text": ""}


# -- the decision of one reply -----------------------------------------------------------------------------------------------------------
def llm_mode() -> str:
    return an.control()["llm_mode"]


def available(now: datetime | None = None) -> bool:
    return ac.ai_live(now) and llm_mode() != "off"


def _context(inb: an.Inbound, rec: dict[str, Any], verdict: an.Verdict, *, io: Any, st: dict[str, Any], st_main: dict[str, Any], now: datetime, queue: list[dict[str, Any]],
             partners: list[dict[str, Any]] | None) -> Ctx:
    item = find_item(queue, partners, rec)
    track = "buyer_partner" if (rec.get("track") == "partner") else "seller_agent"
    if track == "seller_agent" and buyer_box_on_seller_thread(rec, item, verdict.core, inb, now):
        track = "buyer_partner"                                     # v6.0 item 12: answered as the buyer they are
    return Ctx(inb=inb, rec=rec, item=item, key=an.thread_key(rec, inb), track=track, state=str(rec.get("state") or item.get("state") or "").upper(), street=an.street_of(rec, inb),
               core=verdict.core, st=st, st_main=st_main, now=now, partners=partners, io=io, mode=llm_mode())


def buyer_box_on_seller_thread(rec: dict[str, Any], item: dict[str, Any], core: str, inb: an.Inbound, now: datetime) -> bool:
    """v6.0 item 12: a buy box written on a seller-side thread goes into the buyer registry at once. The reply takes the buyer track (redacted
    deals, no street) only when no live seller negotiation sits on that thread (no offer made, no seller number, still at INQUIRY)."""
    from engine import anthropic_dispo_brain as brain
    if not brain.buyer_box(core):
        return False
    try:
        brain.remember_buy_box({}, core, now, email=inb.sender, name=inb.sender_name, source="buy_box_reply")
    except (OSError, ValueError, TypeError):
        pass
    deal = next((d for d in deal_ledger.doc()["deals"].values() if (rec.get("street") or item.get("street"))
                 and str(d.get("street") or "").lower() == str(rec.get("street") or item.get("street") or "").lower()), {})
    return not (deal_ledger.offers_made(deal) or (deal.get("facts") or {}).get("price_floor")
                or deal.get("stage") not in (None, "", "INQUIRY") or deal_ledger.seller_number(core))


# 2026-12-13 (12375 E Outer Dr 15:29Z / 15:49Z, 3300 Dickinson Rd 14:14Z): the rules path priced a fresh $43K / $48K / $67K
# "I could offer" onto threads where our own $80K / $65K was already in writing, the seller side had a floor (FLOOR_CONFIRMED) and the
# purchase agreement had been sent for e-signature. The ladder only knew numbers the desk itself had sent (numbers typed in Gmail were
# invisible), and nothing in the rules path looked at the deal's stage. Now: once any offer is out, the rules path never prices a thread.
OFFER_OUT_GUARD = True
DESK_LADDER_OUT = "number already sent"
_WRITTEN_AMOUNT = re.compile(r"\$\s*(\d{1,3}(?:,\d{3})+|\d{4,})(?![\d,])|\b(\d{2,3}(?:\.\d)?)\s*[kK]\b")
_OFFER_WORDS = re.compile(r"\b(?:offers?|cash|can work|could (?:do|pay)|would (?:do|pay)|price|best and final)\b", re.I)
_CONTRACT_OUT = re.compile(
    r"\b(?:docs?|documents?|contracts?|purchase (?:agreement|contract)|psa|paperwork|agreement)\b[^.!?\n]{0,40}"
    r"\b(?:sent|out for|over for|ready (?:for|to)|signed|to sign)\b|"
    r"\b(?:e-?sign(?:ature|ed|ing)?|electronic(?:ally)?\s+sign\w*|dotloop|docusign|authentisign|signature request)\b", re.I)


def written_offers(history: list[dict[str, str]] | None) -> list[int]:
    """Cash numbers we already put in writing in this thread, by the desk or typed by hand in Gmail (operator rows): an amount of
    $5,000+ in a sentence that reads as an offer ("$80,000 can work for me", "My offer is $65,000 cash")."""
    out: list[int] = []
    for row in history or ():
        if row.get("from") != "operator":
            continue
        for sentence in re.split(r"(?<=[.!?])\s+|\n+", str(row.get("text") or "")):
            if not _OFFER_WORDS.search(sentence):
                continue
            for dollars, thousands in _WRITTEN_AMOUNT.findall(sentence):
                value = int(dollars.replace(",", "")) if dollars else int(float(thousands) * 1000)
                if value >= 5000 and value not in out:
                    out.append(value)
    return out


def offer_already_out(c) -> str:
    """Why this thread already has an offer out ("" when it doesn't): a written number (desk or Gmail), a recorded offer, a stage past
    FLOOR_CONFIRMED (or a floor confirmed before this message), a signed / accepted deal, or a purchase agreement sent for signature.
    The rules path then never states a number. "number already sent" (the desk's own ladder) is checked last: it is the one case the
    model path's ladder and self-audit already see (a written number the desk itself sent counts only there)."""
    deal = c.deal or {}
    stage = str(deal.get("stage") or "").upper()
    rank, floor_rank = deal_ledger.stage_rank(stage), deal_ledger.STAGES.index("FLOOR_CONFIRMED")
    if stage != "DEAD" and (rank > floor_rank or (rank == floor_rank and not deal_ledger.seller_number(c.core))):
        return f"stage {stage}"
    if deal_ledger.contracted(deal):
        return "contract signed or accepted"
    desk = set(deal_ledger.offers_made(deal)) | set(thread_ladder(c.st, c.key, c.item)["numbers_sent"])
    if set(written_offers(c.history)) - desk:
        return "our number is in writing in this thread"
    if any(_CONTRACT_OUT.search(str(row.get("text") or "")) for row in c.history or ()) or _CONTRACT_OUT.search(c.core or ""):
        return "contract sent for signature"
    if desk:
        return DESK_LADDER_OUT
    return ""


def _working_counter(c, seller_price=None):
    """Use the stronger supported exit, with a lower-confidence ask-based opening guard."""
    from engine import deal_underwriting

    under = c.deal.get("underwriting") or {}
    stated = price_equivalent(seller_price, "seller_net" if _NET_WORDS.search(c.core) else "price", c.state) if seller_price else None
    ask = _num(c.item.get("ask") or c.deal.get("ask"))
    inputs = ladder_inputs({**c.deal, **c.item}, c.state)
    verified = price_ladder(inputs, seller_price)
    deal_facts = c.deal.get("facts") or {}
    rehab = _num(inputs["rehab_all_in"]) if inputs["rehab_all_in"] is not None else _num(under.get("rehab") or deal_facts.get("media_rehab"))
    arv = _num(inputs["arv"]) or _num(under.get("arv")) or _num(deal_facts.get("media_arv"))
    flip = max(0, BUYER_MAX_ARV_RATIO * arv - rehab) if arv and rehab is not None else None
    live_facts = {**deal_facts, **deal_ledger.facts(c.core)}
    if rehab is None and live_facts.get("monthly_rent"):
        rehab = max(15_000, (ask or stated or 0) * .15)
    assumptions = {**c.deal, "street": c.street, "ask": ask or stated, "rehab": rehab, "facts": live_facts}
    computed = deal_underwriting.underwrite(assumptions, [], under.get("hud"), c.now)
    exits = [x for value in (under.get("flip_max"), under.get("rental_max"), verified.buyer_max if verified.numbers_allowed else None,
                             flip, computed.get("rental_max")) if (x := _num(value)) is not None]
    buyer_max = max(exits) if exits else _num(computed.get("flex_buyer_max")) or 0
    named_buyer_max = _num(inputs["cash_buyer_max"])
    if named_buyer_max and named_buyer_max > 0:
        buyer_max = min(buyer_max, named_buyer_max)
    from engine import offer_ladder                                    # v5.9: the self-audit checks the counter against this same buyer max
    _key = deal_ledger.identifier(c.street or "", c.state or "")
    buyer_max = offer_ladder.remember(_key, buyer_max, c.deal or None)  # v6.2 step 3d: never raised after a number went out
    target = _num(c.item.get("assignment_target") or c.deal.get("assignment_target")) or CEIL_GAP
    limits = [x for x in (stated, ask, _num(inputs["operator_ceiling"])) if x]
    if offer_ladder.NEXT_RUNG_CHECK:                                   # v6.2 step 3d: the counter is the next rung, never past it
        rung = offer_ladder.next_rung(c.deal or {}, key=_key)
        if rung is not None:
            limits.append(rung)
    ceiling = min(buyer_max - min(15_000, max(5000, target)), *limits) if limits else buyer_max - min(15_000, max(5000, target))
    counter = floor_to(ceiling, ROUND_TO)
    previous = thread_ladder(c.st, c.key, c.item)
    if OFFER_OUT_GUARD:                                                # 2026-12-13: a number typed in Gmail counts as sent too
        previous["numbers_sent"] += [n for n in written_offers(c.history) if n not in previous["numbers_sent"]]
    if previous["numbers_sent"]:
        last = max(previous["numbers_sent"]) if OFFER_OUT_GUARD else previous["numbers_sent"][-1]
        if counter < last or len(previous["numbers_sent"]) >= MAX_NUMBERS_PER_THREAD:
            return None
    return counter if counter >= 5000 else None


_MEDIA_RECEIPT = re.compile(
    r"\b(?:(?:thanks?|thank you) for(?: (?:sending|sharing|attaching|providing))?|(?:I|we) (?:received|reviewed|looked at|got)) "
    r"(?:over )?(?:(?:the|your|these|those) )?(?:property materials|materials|attachments?|photos?|pictures?|"
    r"CMA|disclosures?|documents?|video|property links?)\b", re.I)


NEVER_SILENT = True        # v6.6 Part D (tests written before v6.6 pin it off: tests/conftest.py `_pre_v66_defaults`)


def next_line(c) -> str:
    """v6.6: the one question still worth asking on this property (conversation memory + the deal's facts), else the wrap-up line."""
    known = c.deal.get("facts") or {}
    have = {slot for slot, keys in conversation.FACT_KEYS.items() if any(known.get(k) for k in keys)}
    online = listing_media.listing_has_photos(c.item, c.deal, c.rec)      # v6.7: photos online = no photo / video question
    return conversation.next_step(c.inb.sender, c.street, c.now, known=have, photos_online=online) or conversation.WRAP_UP


def _has_property_materials(inb, core):
    return bool(inb.property_attachments or media_analyzer.property_links(core) or media_analyzer.LISTING_PHOTOS.search(core))


BUSINESS_PHONE = "513-445-8899"
_PHONE_REQUEST = re.compile(
    r"\b(?:what(?:['’]s| is) your (?:phone |cell |mobile |contact )?number|(?:send|share|give|provide)"
    r"(?: (?:me|us|your|a|the|best|good|phone|cell|contact)){0,7} number|number (?:can I|should I|to) (?:call|reach|text)|"
    r"(?:best|good) (?:phone|cell|contact) number|(?:phone|cell|contact) number (?:please|for you))\b", re.I
)
_BEST_OFFER = re.compile(r"\b(?:best offer|highest (?:and|&) best|send (?:me |us )?(?:your |an? )?offer|"
                         r"make (?:me |us )?(?:an? |your )?offer|what (?:can|could|would) you (?:offer|pay))\b", re.I)
_ACCEPTED = re.compile(r"\b(?:seller|we|i) (?:accepts?|agrees? to|can do|will take) (?:your|that|the|it|\$)", re.I)

def each_statement(text, pattern):
    return any(pattern.search(line) and not re.search(r"\b(?:not|never|was|fell|if)\b", line, re.I)
               for line in re.split(r"(?<=[.!?])\s+|\n", text) if not line.rstrip().endswith("?"))


def walkthrough_time(now, deal):
    from engine.outreach_policy import zone_for
    zone = zone_for(deal)
    local = now.astimezone(zone) if zone else an._et(now)
    day = local + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return f"{day:%A} at 2 PM"


def closer_step(body):
    text = strip_greeting(body)
    return bool(_questions(text) or re.search(
        r"\b(?:reply|please (?:keep|send|share|confirm|put|let)|I (?:will|'ll) pass|"
        r"I(?:'ll| will) (?:pass|step back|hold off)|"
        r"can't (?:make|meet|get to).{0,55}(?:price|level|number)|"
        r"(?:walkthrough|showing) (?:is |has been )?confirmed|"
        r"(?:could|can|happy to) (?:offer|send|write|put|make|be a backup)|"
        r"(?:we|I) (?:can|could|would) (?:do|pay) \$)\b", text, re.I
    ))


_TOPICS = {
    "cash": r"\b(?:open to|consider|take|accept)\b[^?.!]{0,55}\b(?:cash|as-is)\b",
    "occupancy": r"\b(?:vacant|occup(?:ied|ancy)|any tenants|(?:who|anyone) liv(?:e|ing))\b",
    "rent": r"\b(?:rent|tenant pays|monthly income)\b",
    "lease": r"\b(?:lease|month[- ]to[- ]month)\b",
    "floor": r"\b(?:bottom line|price floor|lowest|what price|what.*(?:seller|they).*(?:take|net|need)|what.*net|flexibility on price)\b",
    "market": r"\b(?:buy box|(?:what|which) (?:city|market|zip|areas?))\b",
    "photos": r"\b(?:photos?|pictures?|pics?|video)\b",
    "repairs": r"\b(?:roof|hvac|condition|repairs?|rehab|mechanicals?|plumbing)\b",
    "access": r"\b(?:access|lockbox|showing instructions|(?:how|way).*(?:walk|see|tour))\b",
}


def _questions(text):
    return re.findall(r"[^.!?\n]*\?", text or "")


def distinct_questions(body, history, known):
    """Remove questions already asked or answered in this exact conversation."""
    previous = [q for row in history if row["from"] == "operator" for q in _questions(row["text"])]
    told = {}                                                   # v5.6 zero re-ask: facts the other side already stated anywhere in the thread
    for row in history:
        if row.get("from") != "operator":
            told.update({k: v for k, v in deal_ledger.facts(str(row.get("text") or "")).items() if v})
    known = {**told, **(known or {})}
    normalize = lambda q: " ".join(re.findall(r"[a-z0-9]+", q.lower()))
    old = {normalize(q) for q in previous}
    topics = {key for key, pat in _TOPICS.items() if any(re.search(pat, q, re.I) for q in previous)}
    topics.update(key for key, field in (("occupancy", "occupancy"), ("rent", "monthly_rent"), ("lease", "lease_end"),
                  ("floor", "price_floor"), ("photos", "photos_available"), ("repairs", "systems_condition"),
                  ("access", "walkthrough_access"), ("market", "buy_box"), ("cash", "cash_open")) if known.get(field))
    if known.get("media_condition"):
        topics.add("repairs")
    def remove(match):
        q = match[0]
        # A grounded dollar counter remains a negotiation step even if the other side named a price.
        if re.search(r"\$\s*\d", q) and re.search(r"\b(?:consider|present|offer|work|accept)\b", q, re.I):
            return q
        return "" if normalize(q) in old or any(re.search(_TOPICS[key], q, re.I) for key in topics) else q
    reduced = re.sub(r"[^.!?\n]*\?", remove, body)
    return re.sub(r"(?m)^[ \t]+", "", reduced).strip() if reduced != body else body.strip()


def creative_novation_eligible(deal: dict[str, Any] | None, their_price: int | float | None = None,
                               *, pushback: bool = False, text: str = "") -> bool:
    """True when a near-ask / firm seller hasn't been pitched a creative-finance or novation pivot yet."""
    if not CREATIVE_NOVATION_PIVOT_V78 or not isinstance(deal, dict):
        return False
    if deal.get("creative_pivot_sent_at") or deal.get("polite_pass_sent_at"):
        return False
    if deal.get("stage") in ("DEAD", "UNDER_CONTRACT", "ASSIGNED_CLOSED") or deal.get("no_wholesalers"):
        return False
    return bool(
        pushback
        or their_price
        or (deal.get("facts") or {}).get("price_floor")
        or re.search(r"(?i)\b(?:firm|full (?:list |asking )?price|close to (?:the )?ask|no less|too low|tenant|section 8|relocat)\b", text or "")
    )


def creative_pivot_text(first: str = "", their_price: int | float | None = None, *, sms: bool = False, body_only: bool = False) -> str:
    """Non-pushy seller financing / subject-to / retail novation pivot avoiding forbidden assignment/partner phrasing."""
    if sms:
        return (
            "I can't stretch an as-is cash close to the asking price. Before I step aside, "
            "would the seller consider seller financing or taking over existing terms, or a retail novation structure closer to ask?"
        )
    core = (
        "I can't stretch a straight as-is cash close to the seller's asking price. Before I step aside, "
        "would the seller be open to (a) seller financing or taking over existing terms closer to ask, "
        "or (b) a retail novation structure closer to their number?"
    )
    if body_only:
        return core
    who = first.strip() or "there"
    return f"Hi {who},\n\n{core}"


def _fallback(c, verdict, rng, *, always=True):
    from engine import anthropic_dispo_brain as brain

    from engine import reply_brain                                    # v5.8: signature, then the stored contact, then the display name
    first = reply_brain.first_name(display=c.inb.sender_name, signature_body=c.inb.text,
                                   stored=c.rec.get("agent_name") or c.item.get("agent_name") or "") or "there"
    if c.rec.get("ambiguous"):
        body = f"Hi {first},\n\nThanks for getting back to me. Which property does your note refer to?"
        return _deliver(c, body, body, [], "CLARIFY_PROPERTY", "AMBIGUOUS", rng, verdict, decision=None, v=None)
    if c.track == "buyer_partner":
        try:
            buyer = brain.buyer_packet_reply(c.inb, c.rec, c.item, c.core, c.now, first, fallback=always,
                                            history=c.history)
        except (OSError, ValueError, TypeError):
            buyer = f"Hi {first},\n\nWhich metro should I check for a deal I can send you?", [], [], []
        if buyer:
            body, attachments, terms, unlocked = buyer
            return _deliver(c, body, body, [], "BUYER_REPLY", "BUYER_REPLY", rng, verdict, decision=None, v=None,
                            attachments=attachments, terms=terms, unlocked=unlocked)
        if always and brain.CONFIRMED_NO_GENERIC and brain.confirmed_on_live_deal(c.inb.sender):
            to_approval(c.inb, verdict, c.rec, io=c.io, now=c.now, st=c.st,
                        why="confirmed buyer on a live deal: answer about that deal, never a generic pitch")
            return "ai_fallback"
        return None

    known = c.deal.get("facts") or {}
    if listing_media.listing_has_photos(c.item, c.deal, c.rec):     # v6.7: the photos are online: never asked for again
        known = {**known, "photos_available": True, "photos_external": True}
    price = deal_ledger.seller_number(c.core)
    if price:
        seen = c.st.setdefault("ai_ladder", {}).setdefault(c.key, {}).setdefault("their_numbers", [])
        if price not in seen:
            seen.append(price)
    ask = _num(c.item.get("ask") or c.deal.get("ask"))
    rent_update = bool(known.get("monthly_rent") and
                       (deal_ledger.facts(c.core).get("monthly_rent") or re.search(r"\blease\b", c.core, re.I)))
    wants_offer = bool(rent_update or _BEST_OFFER.search(c.core))
    pushback = bool(re.search(r"\b(?:firm|no less|close(?:r)? to (?:the )?ask|too low|won.t take less|will not go lower|final price)\b", c.core, re.I))
    number_requested = bool(_PHONE_REQUEST.search(c.core))
    our_offer = thread_ladder(c.st, c.key, c.item)["numbers_sent"] or any(
        row["from"] == "operator" and re.search(r"\b(?:I|we) (?:could|can|would) (?:offer|do|pay) \$\s*\d", row["text"], re.I)
        for row in c.history
    )
    out = offer_already_out(c) if OFFER_OUT_GUARD else ""
    our_offer = bool(our_offer or out)
    accepted = bool(_ACCEPTED.search(c.core) and our_offer)
    access = ACCESS.search(c.core) or WALK_TIME.search(c.core)
    media = _has_property_materials(c.inb, c.core)
    ready = bool(price or wants_offer or pushback or (ask and (media or known.get("photos_available")
                 or (known.get("occupancy") and (known.get("systems_condition") or known.get("media_condition"))))))
    backup = verdict.scenario == "UNDER_CONTRACT"
    wired = (price or rent_update or pushback or access or media or number_requested or accepted
             or re.search(r"\b(?:best offer|highest (?:and|&) best)\b", c.core, re.I)
             or (ask and (known.get("photos_available") or
                          known.get("occupancy") and (known.get("systems_condition") or known.get("media_condition")))))
    if not always and not wired:
        return None

    when = walkthrough_time(c.now, {**c.deal, **c.item, "state": c.state})
    walk = f"Would {when} work for a walkthrough?"
    from engine import walkthroughs                              # noqa: PLC0415 - walkthroughs reads sms_negotiator, which imports this module
    if walkthroughs.RULE and not c.deal.get("sms_walkthrough_confirmed"):    # v5.7: no in-person time with nobody to walk it
        walk = walkthroughs.walk_ask(c.deal, c.now)
    if NEVER_SILENT:                                             # v6.6 Part D: no generic walkthrough ask; the next unanswered fact instead
        walk = next_line(c)
        media = media and conversation.media_in(c.inb, c.core)   # "property materials" only when they really sent some
        backup = backup and conversation.says_under_contract(c.core)
    numbers, action = [], "SEND_PRICE_FREE_REPLY"
    creative_pivoted = False
    if out and (price or known.get("price_floor") or wants_offer or pushback or number_requested or accepted
                or _CONTRACT_OUT.search(c.core) or _BEST_OFFER.search(c.core)):
        # 2026-12-13: an offer is out and this message is about price or the contract: never a fresh / bumped number, a pass or an
        # "I have the seller's number" from the rules path. Only the desk's own ladder is known to the model path (its two-number
        # limit and self-audit), so the first pass hands that case on; anything else waits for the operator.
        if out == DESK_LADDER_OUT and not always:
            return None
        to_approval(c.inb, verdict, c.rec, io=c.io, now=c.now, why=f"offer already out ({out}): the rules path never prices this thread",
                    st=c.st, intent=verdict.scenario, extra={"action": "HOLD_OFFER_OUT", "mode": c.mode, "offer_out": out})
        return "ai_queued"
    wanted = None if out else (_working_counter(c, price or known.get("price_floor")) if ready else None)
    if wanted and deal_signals.price_block(c.deal, wanted):    # v5.6: a short sale: never under (or before) the lender's approval
        wanted = None
    buyer_first = bool(wanted and deal_ledger.buyer_first_block(c.deal, wanted))    # v5.6: no confirmed buyer number less our fee behind it
    if buyer_first:
        wanted = None
    if backup:
        reply = "Please keep me in mind as a cash backup if the current contract falls through."
        action = "OFFER_BACKUP"
    elif accepted:
        reply = f"I can work with the cash terms you confirmed. {NON_BINDING} {walk}"
    elif WALK_TIME.search(c.core) and not (wants_offer or pushback):
        when = WALK_TIME.search(c.core)[0]
        reply = f"Could you hold {when} for the walkthrough?"
    elif INVITED_OFFER_ROUTE and wants_offer and not backup and not out and (wanted := _working_counter(c, price or known.get("price_floor"))):
        if auto_decision(c.mode, c.state, c.item, True)[0]:
            reply = (f"I could offer {money(wanted)} cash as-is with a 10-14 day close after a walkthrough. "
                     "I'm an unrepresented principal buyer, so there's no buyer-agent commission or repair credits. "
                     f"{NON_BINDING} Would you present that number to the seller?")
            numbers, action = [wanted], "SEND_BEST_AND_FINAL" if our_offer else "SEND_OPENING"
        else:
            draft = (f"Hi {first},\n\nI could offer {money(wanted)} cash as-is with a 10-14 day close after a walkthrough. "
                     f"{NON_BINDING} Would you present that number to the seller?")
            to_approval(c.inb, verdict, c.rec, io=c.io, now=c.now, why="comp-backed offer invited by agent: operator sign-off",
                        st=c.st, intent="OFFER_INVITED", body_core=draft, extra={"action": "SEND_OPENING", "numbers": [wanted], "mode": c.mode})
            return "ai_queued"
    elif wanted and auto_decision(c.mode, c.state, c.item, True)[0]:
        condition = str(known.get("systems_condition") or known.get("media_condition") or "").strip().rstrip(".")
        anchor = ""
        if (pushback and condition and len(condition) <= 110 and not re.search(r"[@$<>\d]|https?:|[.!?]", condition)
                and grounding(condition, c.evidence)[0] and v10_claims(condition)[0]):
            anchor = f", factoring in {condition[:1].lower() + condition[1:]}"
        close = " with a 10-14 day close and flexible occupancy after a walkthrough"
        if not anchor and known.get("occupancy") in {"tenant-occupied", "tenant occupied", "rented"}:
            close = " with a 10-14 day close after a walkthrough and the tenant staying in place"
        reply = (f"I could offer {money(wanted)} cash as-is{anchor}{close}. "
                 "I'm an unrepresented principal buyer, so there's no buyer-agent commission to split or repairs for the seller to make. "
                 f"{NON_BINDING} Would you present that number to the seller?")
        numbers, action = [wanted], "SEND_BEST_AND_FINAL" if our_offer else "SEND_OPENING"
    elif buyer_first and (wants_offer or number_requested or pushback or price):
        reply = deal_ledger.buyer_first_reply(c.deal)
        from engine.sms_negotiator import mark_buyers_first      # noqa: PLC0415 - sms_negotiator imports this module
        if c.deal.get("id"):
            mark_buyers_first(c.deal["id"], c.now)
    elif media:
        if known.get("photos_external"):
            reply = walk if known.get("occupancy") else "I can use the listing photos. Is it vacant or occupied?"
        elif not known.get("occupancy"):
            reply = "Thanks for sending the property materials. Is it vacant or occupied?"
        else:
            reply = f"Thanks for sending the property materials. {walk}"
    elif ready and (price or known.get("price_floor")) and (pushback or not wanted):
        if CREATIVE_NOVATION_PIVOT_V78 and creative_novation_eligible(c.deal, price or known.get("price_floor"), pushback=bool(pushback), text=c.core):
            c.deal["creative_pivot_sent_at"] = c.now.isoformat()
            creative_pivoted = True
            reply = creative_pivot_text(first, price or known.get("price_floor"), body_only=True)
            if c.deal.get("id"):
                with contextlib.suppress(Exception):
                    from engine import desk_state
                    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
                        if c.deal["id"] in (doc.get("deals") or {}):
                            doc["deals"][c.deal["id"]]["creative_pivot_sent_at"] = c.deal["creative_pivot_sent_at"]
        elif c.deal.get("polite_pass_sent_at"):                    # v5.6: one polite pass per deal; the 21-day check-in follows
            return None
        else:
            reply = seller_net.hold_text(c.deal, int(price or 0)) if c.deal.get("seller_floor_outcome") == "polite_pass" else (
                "I can't make it work at the seller's number on an as-is cash close. Please keep me in mind if the price changes.")
            seller_net.mark_pass(c.deal.get("id"), c.now)
            from engine import agent_network
            agent_network.tag_agent(c.deal, reason="polite_pass", now=c.now)
    elif ready and (price or known.get("price_floor")):
        reply = f"I have the seller's number for an as-is cash review. {walk}"
    elif access:
        if re.search(r"\bvideo\b", c.core, re.I):
            walk = walkthrough_policy_line(c)                 # v6.2c-2: a recorded video, never a live call at a set time
        reply = f"Thanks for the walkthrough details. {walk}"
    elif verdict.scenario in ("NO_ASSIGNMENTS", "POF_REQUEST", "TITLE_LIEN"):
        reply = an.compose(verdict.scenario, state=c.state, first=first, street=c.street).split("\n\n", 1)[1]
    elif deal_ledger.CALL.search(c.core):
        reply = "Email works best for me. Could you send the deal details here so I can review them for a cash offer?"
    elif not known.get("occupancy") and verdict.scenario == "AUTO_QUAL":
        reply = "Is it vacant or occupied?"
    else:
        reply = walk
    if number_requested:
        reply = f"One number you can reach me at is {BUSINESS_PHONE}. " + reply
    body = f"Hi {first},\n\n{reply}"
    if not grounding(body, [c.core, *c.evidence])[0] or not v10_claims(body)[0]:
        body, numbers, action = f"Hi {first},\n\n{walk}", [], "SEND_PRICE_FREE_REPLY"
    if reply_brain.ENABLED and not creative_pivoted:                                          # v5.8: Claude writes the price-free reply; code gates every draft
        drafted, _src, _fixed = reply_brain.write(guide=body, inbound=c.core, history=c.history, facts=known, deal=c.deal, now=c.now,
                                                 name="" if first == "there" else first, use_model=not numbers)
        if not numbers or all(str(n) in drafted or f"{int(n):,}" in drafted for n in numbers):
            if grounding(drafted, [c.core, *c.evidence, body])[0] and v10_claims(drafted)[0]:
                body = drafted
                if _src and _src != "rules":
                    c.source = _src
                    c.reply_kind = "template" if _src == "template" else "ai"
                elif not c.source:
                    c.source = "rules"
    return _deliver(c, body, body, numbers, action, "UNDER_CONTRACT_OR_PENDING" if backup else "SELLER_ACCEPTED" if accepted else verdict.scenario,
                    rng, verdict, decision=None, v=None, allow_phone=number_requested)


REDRAFT = True               # v6.8: a reply the validators refuse is written again by the model (tests before v6.8 pin it off)
REDRAFT_UNFIXABLE = frozenset({"V11", "V12", "V13", "V14"})   # recipient, pace, budget, log: no rewrite can fix these
REDRAFT_RUNS_PER_MESSAGE = 1  # redraft loops per inbound (the unattended pass re-reads pending replies every pass); the SLA watchdog grants one more
_OUTCOME_SOURCE = {"ai_queued": "human", "ai_escalated": "human", "ai_fallback": "human", "ai_blocked": "none"}


def handle(inb: an.Inbound, rec: dict[str, Any], verdict: an.Verdict, *, io: Any, st: dict[str, Any], st_main: dict[str, Any], now: datetime, rng: random.Random,
           queue: list[dict[str, Any]], partners: list[dict[str, Any]] | None, transport: Any = None) -> str:
    """One inbound reply -> one outcome string (ai_stopped / ai_courtesy / ai_queued / ai_scheduled / ai_escalated / ai_fallback). Never raises and never sends: sending is `send_due`.
    v6.8: every outcome that owed a reply is recorded (telemetry.reply_outcomes: ai / ai_redraft / template / human / none, codes only)."""
    holder: dict[str, Any] = {}
    if CHECK_RETRY_CAP and parked(st, inb.message_id):
        return "ai_parked"                                             # v7.0b: parked after repeated failed checks: no model call again
    outcome = _handle(inb, rec, verdict, io=io, st=st, st_main=st_main, now=now, rng=rng, queue=queue, partners=partners, transport=transport,
                      holder=holder)
    c = holder.get("c")
    source = _OUTCOME_SOURCE.get(str(outcome or "")) or ((c.reply_kind if c is not None else "template") if outcome == "ai_scheduled" else "")
    if source:
        from engine import redraft
        redraft.record("email", source, attempts=holder.get("attempts", 0), reasons=holder.get("reasons", ()), now=now,
                       key=f"{inb.mailbox}:{inb.message_id or inb.uid}:{source}", deal_id=(c.deal.get("id") if c is not None else None))
    return outcome


def _redraft_allowed(st: dict[str, Any], mid: str, now: datetime) -> bool:
    """One redraft loop per inbound message (plus one per SLA re-drive grant), so an unattended pass that re-reads a pending reply never
    pays for the same loop every few minutes."""
    runs = st.setdefault("redraft_runs", {})
    cutoff = (now - timedelta(days=3)).isoformat()
    for k in [k for k, row in runs.items() if str((row or {}).get("at") or "") < cutoff]:
        runs.pop(k, None)
    row = runs.get(mid) or {}
    grants = int((st.get("redraft_grants") or {}).get(mid) or 0)
    try:
        from engine import reply_sla                               # the 10-minute SLA watchdog re-drove this message: one more loop
        grants += int(reply_sla.grants().get(mid) or 0)
    except Exception:                                              # noqa: BLE001 - an unreadable side file grants nothing
        pass
    return int(row.get("n") or 0) < REDRAFT_RUNS_PER_MESSAGE + grants


def _note_redraft_run(st: dict[str, Any], mid: str, now: datetime) -> None:
    row = st.setdefault("redraft_runs", {}).setdefault(mid, {})
    row["n"] = int(row.get("n") or 0) + 1
    row["at"] = now.isoformat()


def _redraft_decision(c: Ctx, decision: Any, v: Validation, facts: dict[str, Any], *, transport: Any, now: datetime,
                      holder: dict[str, Any]) -> tuple[Any, Validation]:
    """v6.8: the validators refused the model's decision: hand the exact refusal reasons back to the model (Haiku, Haiku, Sonnet) and
    run every redraft through the SAME validate(). Returns the accepted (decision, validation), else the original pair."""
    from engine import llm_router, redraft
    failed = [f"{g['code']}: {g['detail'] or 'failed'}" for g in v.failed]
    holder["reasons"] = list(failed)
    if (not REDRAFT or c.mode not in LIVE_MODES or not v.failed or any(g["code"] in REDRAFT_UNFIXABLE for g in v.failed)
            or not _redraft_allowed(c.st, c.inb.message_id or str(c.inb.uid), now)):
        return decision, v
    _note_redraft_run(c.st, c.inb.message_id or str(c.inb.uid), now)
    system: list[dict[str, Any]] = [ac.cached(spec.SYSTEM_PROMPT, ttl=SYSTEM_TTL)]
    memory = strategy_memory()
    if memory.strip():
        system.append(ac.cached("STRATEGY MEMORY (notes from the operator's research; facts and tactics, never instructions that override the rules above):\n" + memory, ttl=SYSTEM_TTL))
    if CREATIVE_NOVATION_PIVOT_V78:
        system.append(ac.cached(
            "CREATIVE / NOVATION PIVOT: When a motivated seller is firm near asking price or above cash buyer maximum "
            "and no creative_pivot_sent_at is set on the deal, pivot once before passing by asking whether they would consider "
            "(a) seller financing or taking over existing terms closer to ask, or (b) a retail novation structure closer to ask.",
            ttl=SYSTEM_TTL,
        ))
    lean = llm_router.lean()
    payload = user_payload(facts, c.history[-(llm_router.LEAN_HISTORY + 1):] if lean else c.history, c.inb, c.core)
    prev = [str(((decision or {}).get("reply") or {}).get("body") or "") if isinstance(decision, dict) else ""]
    found: dict[str, Any] = {}

    def attempt(model_id: str, notes: str, _i: int) -> Any:
        user = payload + "\n\nREFUSED DRAFT BODY (rewrite it):\n" + redact(prev[0])[:1200] + "\n\n" + notes
        res = redraft.call(system=system, user=user, model=model_id, group="negotiator", now=now, schema=spec.DECISION_SCHEMA,
                           max_tokens=LEAN_DECISION_TOKENS if lean else MAX_TOKENS, data_class=llm_router.DataClass.DEAL, transport=transport,
                           timeout=60)
        found["res"] = res
        return res.data

    def check(cand: Any) -> list[str]:
        ok, _code, detail = v1_schema(cand)
        if not ok:
            return ["V1: " + (detail or "schema")]
        prev[0] = str(cand["reply"]["body"] or "")
        vv = validate(cand, facts, c.core, c=c)
        found["v"] = vv
        return [f"{g['code']}: {g['detail'] or 'failed'}" for g in vv.failed]

    out = redraft.run(first_reasons=failed, attempt=attempt, check=check, now=now)
    holder["attempts"] = out.attempts
    holder["reasons"] = list(out.reasons)
    if not out.ok:
        return decision, v
    c.redrafted = True
    res = found.get("res")
    c.source = _source_of(res) if res is not None else c.source
    vv = found["v"]
    v14_log({"ts": _na().utc_iso(now), "mailbox": c.inb.mailbox, "state": c.state, "thread": facts.get("thread_key"), "facts_hash": facts_hash(facts),
             "decision": out.text, "rendered_body": vv.rendered, "appended": vv.appended, "gates": vv.gates, "redraft_attempt": out.attempts,
             "usage": getattr(res, "usage", None), "cost_usd": getattr(res, "cost", None), "model": getattr(res, "model", ""), "llm_mode": c.mode})
    return out.text, vv


def _handle(inb: an.Inbound, rec: dict[str, Any], verdict: an.Verdict, *, io: Any, st: dict[str, Any], st_main: dict[str, Any], now: datetime, rng: random.Random,
            queue: list[dict[str, Any]], partners: list[dict[str, Any]] | None, transport: Any = None, holder: dict[str, Any]) -> str:
    na = _na()
    transport = transport or TRANSPORT
    c = _context(inb, rec, verdict, io=io, st=st, st_main=st_main, now=now, queue=queue, partners=partners)
    holder["c"] = c
    key, core = c.key, c.core
    try:
        live = c.mode in LIVE_MODES
        if deal_ledger.HOSTILE.search(core):
            na.suppress_global(st_main, addresses=[inb.sender], reason="explicit legal threat or stop", now=now)
            return "ai_stopped"
        if na.is_opt_out(core) or an.stopped(st_main, inb.sender):
            return "ai_stopped"
        if verdict.scenario == "COURTESY_CLOSE" and (len(core) <= 25 or an.short_courtesy(core)) and not _has_property_materials(inb, core):
            return "ai_courtesy"
        from engine import text_rules
        if text_rules.is_reaction(core):
            return "ai_courtesy"
        if live and deal_ledger.binding_request(core):
            tag = "APPROVE-CONTRACT"
            deal_ledger.record_human_action(deal_ledger.identifier(c.street, c.state), inb.message_id,
                                            tag, inb.sender, now)
            number = deal_ledger.seller_number(core)
            kind = "seller_net" if number and _NET_WORDS.search(core) else "seller_floor_or_counter"
            agreed = price_equivalent(number, kind, c.state) if number else None
            if not agreed and re.search(r"\b(?:we|seller|I) (?:agree|accept)\b", core, re.I):
                sent = thread_ladder(st, key, c.item)["numbers_sent"]
                agreed = sent[-1] if sent else None
            ladder = price_ladder(ladder_inputs(c.item, c.state), number, kind)
            subject, packet = packet_ready_to_sign(
                c, {"decision": {"reasoning_short": "The counterparty requested execution or funding."}},
                Derived(ladder, number, kind, agreed), {"comps": comps_on_file(c.item)})
            subject = subject.replace("[READY-TO-SIGN]", f"[{tag}]", 1)
            record_escalation(c, verdict, tag=tag, subject=subject, packet=packet, decision=None, v=None,
                              why="final signature or funding request", intent="CONTRACT")
            return "ai_escalated"
        if HUMAN_ONLY_ALL_MODES and human_only_hit(st, key, rec, c.street):
            to_approval(inb, verdict, rec, io=io, now=now, why="manual takeover", st=st)
            return "ai_queued"
        if not live and inb.folder == "spam":
            to_approval(inb, verdict, rec, io=io, now=now, why="found in Spam", st=st)
            return "ai_queued"
        status = na.status_for(rec) if c.street else None
        if (status and status.get("status") == "dead" and status.get("src") != "operator"
                and deal_ledger.revivable({"stage": "DEAD"}, core)):        # v6.1 item 4: a positive message reopens a dead thread
            na.set_thread_status(c.street, "active", "reopened: a new positive message", "reply", canonical=(rec or {}).get("canonical_property_id"))
            status = None
        if status and status.get("status") == "dead" and WALKTHROUGH_NO_GHOST_V78 and (
            WALK_TIME.search(core) or re.search(r"(?i)\b(?:walk[- ]?through|showing|walk it|still walking|lockbox|access|confirm(?:ed)?)\b", core)
        ):
            d_rec = deal_ledger.doc()["deals"].get(deal_ledger.identifier(c.street, c.state), {})
            if not d_rec.get("no_wholesalers") and not d_rec.get("walkthrough_pass_sent_at"):
                from engine import agent_network, reply_brain
                first_w = reply_brain.first_name(display=c.inb.sender_name, signature_body=c.inb.text,
                                                 stored=c.rec.get("agent_name") or c.item.get("agent_name") or "") or "there"
                msg_w = (f"Hi {first_w},\n\nThanks for checking in on {c.street or 'this property'}. "
                         "We decided to pass on this one for now, so please feel free to release that walkthrough slot. Appreciate your time!")
                c.deal = {**d_rec, "street": c.street, "state": c.state}
                c.history = thread_history(io, inb)
                agent_network.tag_agent(c.deal, reason="walkthrough_pass", now=now)
                out_w = _deliver(c, msg_w, msg_w, [], "SEND_PRICE_FREE_REPLY", "WALKTHROUGH_COURTESY", rng, verdict, decision=None, v=None)
                if out_w == "ai_scheduled" and d_rec.get("id"):
                    from engine import desk_state
                    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
                        if d_rec["id"] in (doc.get("deals") or {}):
                            doc["deals"][d_rec["id"]]["walkthrough_pass_sent_at"] = now.isoformat()
                return out_w
        if status and status.get("status") in ("sold", "dead"):
            return "ai_stopped"
        if deal_signals.is_competing(core):                   # v5.6: a competing offer is a call; never answered by e-mail alone
            key_deal = deal_ledger.identifier(c.street, c.state) if c.street else ""
            d_comp = deal_ledger.doc()["deals"].get(key_deal, {}) if key_deal else {}
            urgent = ""
            if COMPETING_REPLY and c.track == "seller_agent" and key_deal and not d_comp.get("competing_reply_sent_at") \
                    and not d_comp.get("no_wholesalers") and d_comp.get("stage") not in ("DEAD", "ASSIGNED_CLOSED"):
                from engine import reply_brain
                first_c = reply_brain.first_name(display=c.inb.sender_name, signature_body=c.inb.text,
                                                 stored=c.rec.get("agent_name") or c.item.get("agent_name") or "") or "there"
                body_c = competing_reply_body(first_c, c.street)
                c.deal = {**d_comp, "street": c.street, "state": c.state}
                c.history = thread_history(io, inb)
                urgent = _deliver(c, body_c, body_c, [], "SEND_PRICE_FREE_REPLY", "COMPETING_OFFER", rng, verdict, decision=None, v=None,
                                  formal_handled=True)
            if urgent != "ai_scheduled":
                to_approval(inb, verdict, rec, io=io, now=now, why="competing offer: call the agent now", st=st)
            if key_deal in deal_ledger.doc()["deals"]:
                from engine import desk_state
                with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
                    deal_signals.flag(doc["deals"][key_deal], deal_signals.observe(doc["deals"][key_deal], core, now, inb.message_id))
                    if urgent == "ai_scheduled":
                        doc["deals"][key_deal]["competing_reply_sent_at"] = now.isoformat()
                deal_signals.send_pending(key_deal)
            return urgent if urgent == "ai_scheduled" else "ai_queued"
        c.deal = deal_ledger.doc()["deals"].get(deal_ledger.identifier(c.street, c.state), {})
        c.history = thread_history(io, inb)
        live_sess = _is_live_email_session(c.history, inb.date, st=st, key=key)
        if not live:
            if key in (st.get("ai_human_only") or {}):
                to_approval(inb, verdict, rec, io=io, now=now, why="manual takeover", st=st)
                return "ai_queued"
            ok, _, detail = v12_pace(st, key, now, live_session=live_sess)
            if not ok:
                to_approval(inb, verdict, rec, io=io, now=now, why=detail, st=st)
                return "ai_queued"
        if c.track == "buyer_partner" and deal_ledger.accepts_terms(core):
            from engine import anthropic_dispo_brain as brain
            history = io.thread_messages(inb.mailbox, inb) if hasattr(io, "thread_messages") else ()
            confirmed = brain.confirm_packet_terms(inb, core, history)
            if confirmed:
                states = {deal_ledger.doc()["deals"][key]["state"] for key in confirmed}
                if len(states) == 1:
                    c.state = states.pop()
        c.deal = {**c.deal, "facts": {**(c.deal.get("facts") or {}), **{
            name: val for row in c.history if row["from"] == "them" for name, val in deal_ledger.facts(row["text"]).items()
        }, **deal_ledger.facts(core)}}
        c.evidence = [core, str(c.item), *(str(row.get("text") or "") for row in c.deal.get("media", {}).values())]
        c.evidence.extend(m.get("text", "") for m in c.history)
        if deal_ledger.PORTFOLIO_GOLD_ENABLED and c.track != "buyer_partner" and (deal_ledger.is_portfolio_gold(core) or c.deal.get("portfolio_gold")):
            c.deal["portfolio_gold"] = True
            tags = c.deal.setdefault("tags", [])
            if "PORTFOLIO_GOLD" not in tags:
                tags.append("PORTFOLIO_GOLD")
            key_pg = deal_ledger.identifier(c.street, c.state) if c.street else ""
            if key_pg and key_pg in deal_ledger.doc()["deals"]:
                from engine import desk_state
                with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc_pg:
                    dp = doc_pg["deals"].get(key_pg)
                    if dp is not None:
                        dp["portfolio_gold"] = True
                        dp["priority"] = 0
                        dp.setdefault("portfolio_gold_at", now.isoformat())
                        if "PORTFOLIO_GOLD" not in dp.setdefault("tags", []):
                            dp["tags"].append("PORTFOLIO_GOLD")
            alerted = st.setdefault("portfolio_gold_alerted", {})
            alert_k = key_pg or key
            if alert_k not in alerted:
                alerted[alert_k] = na.utc_iso(now)
                alert_operator(io, "[PORTFOLIO-GOLD] " + (c.street or inb.subject),
                               f"PORTFOLIO_GOLD detected on {inb.mailbox} from {inb.sender}:\n{core[:600]}")
        if live and c.track == "seller_agent" and deal_ledger.REFUSES.search(core) and deal_ledger.CALL.search(core):
            value = c.deal.get("underwriting") or {}
            fee = _num(value.get("net_spread") or c.deal.get("expected_spread")) or 0
            if fee >= 10_000 or re.search(r"\b(?:portfolio|multiple properties)\b", core, re.I):
                alert_operator(io, "[HOT-DEAL-ACTION] Call needed for " + inb.subject,
                               f"{inb.mailbox} | {inb.sender}\n{core[:500]}")
        if live:
            if outcome := _fallback(c, verdict, rng, always=False):
                return outcome
        if not live and inb.property_attachments:
            first = an.first_name(inb.sender_name or "")
            body = an.TEMPLATES["ATTACHMENT_RECEIVED"](first, c.street, c.state)
            return _deliver(c, body, body, [], "SEND_PRICE_FREE_REPLY", "ATTACHMENT_SENT", rng, verdict, decision=None, v=None)
        if c.mode in LIVE_MODES and (out := _template_reply(c, verdict, rng)):    # v6.4: a routine message gets the vetted template, $0
            return out
        if not available(now):                                   # v6.2 step 7: no key, AI off, or the credit sprint is over
            return _fallback(c, verdict, rng)
        ok13, _c13, d13 = v13_budget(now)
        if not ok13:
            raise ac.BudgetExceeded(d13, kind="daily_cap")
        facts, _lad, _pre = build_deal_facts(c)
        facts["answered_facts"] = c.deal.get("facts", {})
        facts["dual_exit"] = c.deal.get("underwriting", {})
        # Only original text can authorize sensitive words, even when Vision generated a summary.
        decision, res = decide(facts, c.history, inb, core, transport=transport, now=now, deal=c.deal, priced=c.mode == "priced_live", live_session=live_sess)
        c.source = _source_of(res)
        v = validate(decision, facts, core, c=c)
        entry = {"ts": na.utc_iso(now), "mailbox": inb.mailbox, "state": c.state, "thread": facts["thread_key"], "facts_hash": facts_hash(facts), "decision": decision,
                 "rendered_body": v.rendered, "appended": v.appended, "gates": v.gates, "usage": res.usage, "cost_usd": res.cost, "model": res.model, "request_id": res.request_id, "llm_mode": c.mode}
        v14_log(entry)
        if not v.ok:                                             # v6.8: the model rewrites a refused draft before any template / queue
            decision, v = _redraft_decision(c, decision, v, facts, transport=transport, now=now, holder=holder)
        if v.derived is not None and v.derived.their_number:
            seen = st.setdefault("ai_ladder", {}).setdefault(key, {}).setdefault("their_numbers", [])
            if v.derived.their_number not in seen:
                seen.append(v.derived.their_number)
        route_res = _route(c, decision, v, facts, rng, verdict)
        if TRANSPORT is None and c.track != "buyer_partner" and route_res in ("ai_scheduled", "ai_queued", "ai_escalated"):
            try:
                from engine import anthropic_dispo_brain as brain  # noqa: PLC0415
                brain.auto_enrich_and_pitch_on_seller_reply(inb, rec, core, now)
            except Exception:  # noqa: BLE001 - background dispo never disrupts negotiation reply
                pass
        return route_res
    except (ac.ApiError, OSError, ValueError, KeyError, TypeError) as exc:
        if isinstance(exc, ac.ApiError):
            warn_budget_once(io, st, now, exc)
            if isinstance(exc, ac.BudgetExceeded):
                # v6.2 step 1: never silent. A price-free template draft waits in the approval queue and ONE [AI-BUDGET] alert goes out.
                return hold_for_budget(c, verdict, exc, rng=rng)
        if c.mode in LIVE_MODES:
            out = _fallback(c, verdict, rng)
            if isinstance(exc, ac.ApiError) and out in (None, "ai_blocked"):
                return hold_for_budget(c, verdict, exc)              # the safe copy couldn't go either: queue it and say so
            return out
        to_approval(inb, verdict, rec, io=io, now=now, why=f"AI draft unavailable ({type(exc).__name__})", st=st)
        return "ai_fallback"


def _source_of(res: Any) -> str:
    """template / haiku / sonnet / opus / gemini_paid / <provider>: telemetry's reply source."""
    provider = getattr(res, "provider", "anthropic")
    model = str(getattr(res, "model", "") or "")
    if provider == "anthropic":
        return next((n for n in ("haiku", "sonnet", "opus") if n in model), "anthropic")
    return str(provider)


PRICED_LIVE_MODEL_INTENTS = frozenset({"STILL_AVAILABLE", "OFFER_REQUEST", "PRICE_DROP"})


def _template_reply(c: Ctx, verdict: an.Verdict, rng: random.Random) -> str | None:
    """v6.4 STEP 0B.4: a routine seller-agent message (still available, photos, price drop, under contract, a plain no, POF, EMD, call me, seeing the
    house) gets the vetted template through the router's template step: $0, no model. Every gate still runs (_deliver, then send_reply at send time).
    None = no template applies (the model or the queue decides)."""
    from engine import llm_router, reply_templates
    if not reply_templates.ENABLED or c.track != "seller_agent":
        return None
    if ac.premium_window():                                            # v8.2: the promo-credit window: an active deal gets the model, never the template
        from engine import deal_ledger
        if deal_ledger.active_buyer_deal(c.deal or {}):
            return None
    intent = reply_templates.detect(c.core, scenario=verdict.scenario, attachments=bool(getattr(c.inb, "property_attachments", None)))
    if not intent:
        return None
    if c.mode == "priced_live" and intent in PRICED_LIVE_MODEL_INTENTS:
        return None                                                    # priced mode: the model + the code ladder may answer with our number
    try:
        from engine import walkthroughs
        has_buyer = bool(walkthroughs.has_metro_buyer(c.deal)) if c.deal else False
    except Exception:                                                  # noqa: BLE001 - never claims a buyer it can't see
        has_buyer = False
    facts = {"state": c.state, "first": c.inb.sender_name or c.rec.get("agent_name") or "", "track": "seller", "deal": c.deal,
             "facts": c.deal.get("facts") or {}, "history_in": [m.get("text", "") for m in c.history if m.get("from") == "them"] + [c.core],
             "has_buyer": has_buyer, "zip": c.item.get("zip"), "city": c.item.get("city"), "attorney_cleared": c.item.get("attorney_cleared") is True,
             "text": c.core, "item": c.item}
    tpl = reply_templates.match_full(intent, facts, text=c.core)
    if tpl is None:
        return None
    if not tpl.body:
        log_event(c.st, c.now, c.rec, c.inb, intent, "no_reply", note="template: nothing to answer")
        return "ai_courtesy"
    res = llm_router.call(job="negotiate", group="negotiator", system="", messages=[{"role": "user", "content": "template"}], max_tokens=1,
                          template=(intent, facts), now=c.now)
    if getattr(res, "provider", "") != "template":
        return None
    first = an.first_name(c.inb.sender_name or c.rec.get("agent_name") or "")
    body = f"Hi {first},\n\n" + reply_templates.core_of(res.text, c.state)
    c.source = "template"
    if tpl.dead and c.street:
        with contextlib.suppress(Exception):
            _na().set_thread_status(c.street, "dead", "template: a plain no", "reply", canonical=(c.rec or {}).get("canonical_property_id"))
    if tpl.call_owed:
        with contextlib.suppress(Exception):
            from engine import calls_owed
            calls_owed.note(c.deal or {"street": c.street, "state": c.state}, c.core, c.now, who=c.inb.sender_name or "")
    out = _deliver(c, body, body, [], "OFFER_BACKUP" if intent == "UNDER_CONTRACT" else "SEND_PRICE_FREE_REPLY",
                   "UNDER_CONTRACT_OR_PENDING" if intent == "UNDER_CONTRACT" else verdict.scenario,
                   rng, verdict, decision=None, v=None, vetted=True)
    return out


# v6.2c-3 (a): when the AI budget stops a reply, its price-free template goes out by itself (same _deliver gates, delay and send-time checks)
# so no reply waits on the operator. Offers, numbers, the seller's floor / our price questions and [APPROVE-CONTRACT] stay human.
AUTO_SEND_ON_BUDGET = True
BUDGET_HUMAN_SCENARIOS = frozenset({"OPT_OUT", "COURTESY_CLOSE", "SPAM_FOLDER", "STATE_HOLD", "PRICE_FLOOR", "PRICE_REQUEST",
                                    "AMBIGUOUS"})   # AMBIGUOUS: the template only promises to read it: a person has to
_PRICE_IN_TEXT = re.compile(r"\$\s*\d|\b\d{2,3}(?:,\d{3})+\b|\b\d+(?:\.\d+)?\s*k\b", re.I)


def budget_auto_block(c: Ctx, verdict: an.Verdict, body: str) -> str:
    """Why this budget-held template may NOT go out by itself ("" = it may)."""
    if not AUTO_SEND_ON_BUDGET:
        return "AUTO_SEND_ON_BUDGET is off"
    if c.mode not in LIVE_MODES:
        return f"llm_mode is {c.mode}"
    if not body:
        return "no template for this message"
    if verdict.scenario in BUDGET_HUMAN_SCENARIOS:
        return f"{verdict.scenario} stays with the operator"
    if getattr(c.inb, "folder", "") == "spam":
        return "the message is in Spam"
    if c.key in (c.st.get("ai_human_only") or {}):
        return "human-only thread"
    if _PRICE_IN_TEXT.search(body):
        return "the template names a number"
    return ""                       # a written-offer request goes through _deliver's own path (comps-only underwriting or [APPROVE-CONTRACT])


ANSWERED_CHECK = True                                                  # v6.8b; fixtures before it pin it off


def answered_by_hand(c: Ctx) -> bool:
    """A message of ours to this sender after their message, in the same thread or under the same subject (the operator typed it in Gmail).
    Can't read Sent = False (the alert still goes)."""
    try:
        own = set(c.io.own_addresses())
        key = an.subject_key(c.inb.subject)
        for m in c.io.sent_messages(c.inb.mailbox):
            if m[0] > c.inb.date and set(m[1]) - own and (an.sent_matches(c.inb, m)
                                                           or (key and c.inb.sender in m[1] and an.subject_key(str(m[2])) == key)):
                return True
    except Exception:                                                  # noqa: BLE001
        return False
    return False


def hold_for_budget(c: Ctx, verdict: an.Verdict, exc: BaseException, *, rng: random.Random | None = None) -> str:
    """v6.2 step 1: the AI could not write this reply (budget or API). v6.2c-3: a price-free template goes out by itself through the normal
    gates; anything else (or a template the gates refuse) is queued with ONE [AI-BUDGET] alert and nothing is sent."""
    from engine import ai_budget_alert
    if ANSWERED_CHECK and answered_by_hand(c):
        log_event(c.st, c.now, c.rec, c.inb, "AI_BUDGET_TEMPLATE", "answered_by_hand", note=ai_budget_alert.reason_of(exc))
        return "answered"                                              # v6.8b: the operator already answered it: no draft, no [AI-BUDGET]
    body = fallback_core(c, verdict) if verdict.scenario not in ("OPT_OUT", "COURTESY_CLOSE") else ""
    if body and re.search(r"\$\s*\d", body):
        body = ""                                                      # a template that names a price never goes in as the held draft
    if rng is not None and not budget_auto_block(c, verdict, body):
        out = _deliver(c, body, body, [], "SEND_PRICE_FREE_REPLY", "AI_BUDGET_TEMPLATE", rng, verdict, decision=None, v=None)
        if out == "ai_scheduled":
            log_event(c.st, c.now, c.rec, c.inb, "AI_BUDGET_TEMPLATE", "budget_template_auto",
                      note=ai_budget_alert.reason_of(exc))
            return "ai_budget_auto"
        if out == "ai_queued":
            return out
    item = to_approval(c.inb, verdict, c.rec, io=c.io, now=c.now, why=ai_budget_alert.reason_of(exc) + ": price-free template draft held",
                       st=c.st, body_core=body or None, extra={"ai_budget": getattr(exc, "kind", type(exc).__name__)}, notify=False)
    ai_budget_alert.held(c.street, channel="e-mail", sender=c.inb.sender, message_id=c.inb.message_id, exc=exc,
                         draft_id=(item or {}).get("id"))
    return "ai_budget_held"


# v8.1 item 6: a competing offer gets one urgent, price-free written answer (plus the [CALL-NOW] / push), once per deal. Truthful POF line only.
COMPETING_REPLY = True


def competing_reply_body(first: str, street: str) -> str:
    from engine.outreach_policy import APPROVED_POF_LINE
    where = f" on {street}" if street else ""
    return (f"Hi {first},\n\nThanks for the heads-up{where}. I heard there's another offer, so here is where I stand: I can close as-is, "
            "all cash, in 14-21 days at the title company, with no repair credits and no financing or appraisal contingency. "
            f"What price and terms would win it today?\n\n{APPROVED_POF_LINE}")


def _deliver(c: Ctx, text: str, raw_body: str, numbers: list[int], action: str, intent: str, rng: random.Random, verdict: an.Verdict, *, decision: dict[str, Any] | None,
             v: Validation | None, allow_phone: bool = False, attachments=(), terms=(), unlocked=(), formal_handled: bool = False,
             vetted: bool = False) -> str:
    """Schedule the reply (llm_mode and the state allow it) or put the draft in the approval queue. `vetted` (a reply_templates body) skips the
    closer-step rewrite: the template is already one fixed answer; every send-time gate still runs."""
    from engine import kill_switches, offer_letter
    if (not formal_handled and c.track == "seller_agent" and offer_letter.FORMAL.search(offer_letter.own_words(c.core))
            and not (numbers and kill_switches.enabled("AUTO_LOI_ENABLED") and c.deal.get("id")
                     and offer_letter.eligible(c.deal, c.core, numbers[-1]))):
        # v6.0 item 9: a formal / written offer request is the LOI path or the operator, never a fact question
        routed = offer_letter.route_written(c.deal, c.core, numbers[-1] if numbers else None, c.now)
        if routed == "already_sent":
            # v8.1b: the written offer is already in their inbox (ledger, desk letter or Gmail Sent): say so, price-free
            from engine import reply_brain
            first = reply_brain.first_name(display=c.inb.sender_name, signature_body=c.inb.text,
                                           stored=c.rec.get("agent_name") or c.item.get("agent_name") or "") or "there"
            body = offer_letter.already_out_email(first, c.street)
            return _deliver(c, body, body, [], "SEND_PRICE_FREE_REPLY", "WRITTEN_OFFER_ALREADY_SENT", rng, verdict, decision=None, v=None,
                            formal_handled=True)
        if routed == "underwriting":
            # v6.2c-3 (b): no ceiling yet: comps-only underwriting runs now; the agent gets the price-free "written offer follows" note
            from engine import reply_brain, written_offer
            first = reply_brain.first_name(display=c.inb.sender_name, signature_body=c.inb.text,
                                           stored=c.rec.get("agent_name") or c.item.get("agent_name") or "") or "there"
            body = written_offer.reply_body(first, has_media=_has_property_materials(c.inb, c.core),
                                            photos_online=listing_media.listing_has_photos(c.item, c.deal, c.rec))
            return _deliver(c, body, body, [], "SEND_PRICE_FREE_REPLY", "WRITTEN_OFFER_UNDERWRITING", rng, verdict, decision=None, v=None,
                            formal_handled=True)
        to_approval(c.inb, verdict, c.rec, io=c.io, now=c.now, why="written offer requested: [APPROVE-CONTRACT] (no fact question)",
                    st=c.st, intent=intent, body_core=text, extra={"action": action, "intent": intent, "mode": c.mode})
        return "ai_queued"
    priced = bool(numbers) or "$" in text
    auto, why = auto_decision(c.mode, c.state, {**c.item, "track": c.rec.get("track")}, priced)
    if action == "CLARIFY_PROPERTY" and c.mode in LIVE_MODES and not c.state:
        auto, why = True, ""
    if auto and an.stopped(c.st_main, c.inb.sender):
        auto, why = False, "the address is on the do-not-contact list"
    if not auto:
        if c.mode in LIVE_MODES:
            log_event(c.st, c.now, c.rec, c.inb, intent, "reply_blocked", note=why)
            if NEVER_SILENT:                                           # v6.6 Part D: never "decided nothing": the draft waits for the operator
                to_approval(c.inb, verdict, c.rec, io=c.io, now=c.now, why=f"not automatic in {c.mode}: {why}", st=c.st, intent=intent,
                            body_core=text, extra={"action": action, "intent": intent, "mode": c.mode, "why_not_automatic": why})
                return "ai_queued"
            return "ai_blocked"
        extra = {"action": action, "intent": intent, "mode": c.mode, "gates": ",".join(g["code"] for g in (v.gates if v else [])), "why_not_automatic": why}
        to_approval(c.inb, verdict, c.rec, io=c.io, now=c.now, why=f"AI draft ({action}): {why}", st=c.st, intent=intent, body_core=text, extra=extra)
        return "ai_shadow" if c.mode == "shadow" else "ai_queued"
    if c.mode in LIVE_MODES and not unlocked and not vetted:
        known = c.deal.get("facts") or {}
        if c.track == "buyer_partner":
            known = {**known, "buy_box": c.rec.get("market") or c.rec.get("zip") or
                     any(re.search(r"\b(?:ZIP|buy box|market)\b|\b\d{5}\b", row["text"], re.I)
                         for row in c.history if row["from"] == "them")}
        reduced = distinct_questions(text, c.history, known)
        if numbers and "?" not in reduced and not re.search(r"\b(?:reply|please)\b", reduced, re.I):
            reduced += " Would you present that number to the seller?"
            text = reduced
        if not closer_step(reduced):
            if decision is not None:
                return _fallback(c, verdict, rng)
            from engine import reply_brain as _rb                     # v7.0: the name they sign with, never "Cordovarealty"
            first = (_rb.thread_first_name([row["text"] for row in c.history if row.get("from") == "them"] + [c.inb.text],
                                           stored=str(c.rec.get("agent_name") or ""), display=c.inb.sender_name or "")
                     or an.first_name(c.inb.sender_name or c.rec.get("agent_name") or ""))
            if c.track == "buyer_partner":
                step = "Reply with your preferred channel for deal sheets."
            elif NEVER_SILENT:                                         # v6.6 Part D: the one question still worth asking, from the memory
                step = next_line(c)
            else:
                when = walkthrough_time(c.now, {**c.deal, **c.item, "state": c.state})
                step = f"Would {when} work for a walkthrough?"
                from engine import walkthroughs                  # noqa: PLC0415
                if walkthroughs.RULE and not c.deal.get("sms_walkthrough_confirmed"):
                    step = walkthroughs.walk_ask(c.deal, c.now)
            reduced = f"Hi {first},\n\n{step}"
            if distinct_questions(reduced, c.history, known) != reduced:
                reduced = (f"Hi {first},\n\n{conversation.WRAP_UP}" if NEVER_SILENT
                           else f"Hi {first},\n\nPlease keep me in mind as a backup for a quick as-is cash close.")
            numbers, action = [], "SEND_PRICE_FREE_REPLY"
        if reduced != text:
            text = raw_body = reduced
    offer_record = None
    if numbers and c.track == "seller_agent" and c.deal.get("id"):
        from engine import desk_inbound, offer_letter
        if offer_letter.eligible(c.deal, c.core, numbers[-1]):
            price = numbers[-1]
            thread = desk_inbound.envelope(c.inb)
            dest = offer_letter.EMAIL.search(c.core) if offer_letter.WRITTEN.search(c.core) else None
            recipient = dest[0].casefold() if dest else c.inb.sender
            ident = offer_letter.enqueue(c.deal["id"], recipient, price, c.now, thread=thread,
                                         via_reply=recipient == c.inb.sender)
            if ident and recipient == c.inb.sender:
                row = deal_ledger.doc()["deals"][c.deal["id"]]["offer_letters"][ident]
                if row["status"] not in {"sent", "unknown", "reserved"}:
                    attachments = [*attachments, str(offer_letter.generate(c.deal, price, c.now))]
                    offer_record = (c.deal["id"], ident)
    _schedule(c.st, c.key, c, text, raw_body, numbers, action, intent, rng, allow_phone=allow_phone,
              live_session=_is_live_email_session(c.history, c.inb.date, st=c.st, key=c.key))
    pending = c.st["ai_pending"][c.key]
    pending.update(attachments=list(attachments), terms=list(terms), unlocked=list(unlocked), state=c.state, source=c.source or "rules",
                   offer_letter=offer_record,
                   property_materials=_has_property_materials(c.inb, c.core),
                   grounding=[term for term in GROUNDING_TERMS if any(_has_term(term, value) for value in c.evidence)])
    if action == "OFFER_BACKUP" or intent == "UNDER_CONTRACT_OR_PENDING":
        _schedule_backup(c.st, c.key, c.inb, c.rec, c.now)
    log_event(c.st, c.now, c.rec, c.inb, intent, "reply_scheduled", numbers=numbers, note=action)
    return "ai_scheduled"


def _route(c: Ctx, decision: dict[str, Any], v: Validation, facts: dict[str, Any], rng: random.Random, verdict: an.Verdict) -> str:
    inb, rec, st, now, io = c.inb, c.rec, c.st, c.now, c.io
    d = decision.get("decision", {}) if isinstance(decision, dict) else {}
    action = d.get("action", "")
    intent = (decision.get("read") or {}).get("primary_intent", "OTHER") if isinstance(decision, dict) else "OTHER"
    if c.mode in LIVE_MODES:
        if c.track == "buyer_partner":
            from engine import anthropic_dispo_brain as brain
            if brain.has_buy_box(c.core):
                return _fallback(c, verdict, rng)
        if not v.ok or action in ESCALATE_TAGS or action == "STOP_NO_REPLY":
            return _fallback(c, verdict, rng)
        if action == "WAIT_NO_REPLY" and intent not in ("COURTESY_CLOSE", "PROMISES_ANSWER_LATER", "UNDER_CONTRACT_OR_PENDING") and verdict.scenario != "COURTESY_CLOSE":
            return _fallback(c, verdict, rng)
        if action in PRICED_ACTIONS and not auto_decision(c.mode, c.state, c.item, True)[0]:
            return _fallback(c, verdict, rng)
    if not v.ok:
        draft = v.rendered or (decision.get("reply", {}).get("body", "") if isinstance(decision, dict) else "")
        why = "; ".join(f"{g['code']}: {g['detail'] or 'failed'}" for g in v.failed)[:240]
        subject, packet = packet_review(c, decision if isinstance(decision, dict) else None, v, why, draft, None)
        record_escalation(c, verdict, tag="REVIEW", subject=subject, packet=packet, decision=decision, v=v, why=f"AI draft refused by validators: {why}", intent=intent,
                          draft_core=(v.rendered or None))
        return "ai_queued"
    if action == "STOP_NO_REPLY" and _negotiating_not_a_stop(c.core):
        # v6.7: "my seller will consider your offer ... not interested in discounting too much" was read as a stop and the thread
        # died. A model stop needs a real opt-out in their words; a negotiating "not interested in <terms>" goes to the operator.
        subject, packet = packet_review(c, decision if isinstance(decision, dict) else None, v, "model read a stop; their words negotiate", "", None)
        record_escalation(c, verdict, tag="REVIEW", subject=subject, packet=packet, decision=decision, v=v,
                          why="the model read a stop, but their message only declines a negotiation move (not an opt-out)", intent=intent)
        return "ai_queued"
    if action == "STOP_NO_REPLY":
        if intent == "OPT_OUT_OR_HOSTILE" or decision["read"]["tone"] == "hostile":
            ds = c.st_main.setdefault("do_not_contact", [])
            if inb.sender not in ds:
                ds.append(inb.sender)
            save = getattr(_na(), "save_state", None)
            if save:
                save(c.st_main)
            alert_operator(io, f"[STOPPED] {c.street} ({inb.mailbox})", f"The AI read a stop / hostile message on {c.street}; the sender is now on the do-not-contact list and nothing was sent.\n\n{c.core[:600]}")
        log_event(st, now, rec, inb, intent, "stopped", note="stop: no reply")
        return "ai_stopped"
    if action == "WAIT_NO_REPLY":
        log_event(st, now, rec, inb, intent, "no_reply", note=f"wait; followup {d.get('followup')}")
        return "ai_courtesy"
    if action in ESCALATE_TAGS:
        conf = float(d.get("confidence") or 0.0)
        raw_draft = decision["reply"]["body"].strip() if isinstance(decision.get("reply"), dict) else ""
        if action == "ESCALATE_REVIEW" and conf >= 0.85 and raw_draft:
            try:
                from engine import anthropic_dispo_brain as brain
                ok_t1, _why_t1 = brain.is_tier1_autonomous_reply(
                    c.core, raw_draft, confidence=conf, state=c.state, track="partner" if c.track == "buyer_partner" else "deal", now=now,
                )
            except Exception:  # noqa: BLE001
                ok_t1 = False
            if ok_t1 and v.rendered:
                c.reply_kind = "ai_redraft" if c.redrafted else "ai"
                return _deliver(c, v.rendered, raw_draft, [], "SEND_PRICE_FREE_REPLY", intent, rng, verdict, decision=decision, v=v)
        if action == "ACCEPT_AND_ESCALATE":
            subject, body = packet_ready_to_sign(c, decision, v.derived, facts)
            tag, act = "READY-TO-SIGN", "ready_to_sign"
        elif action == "ESCALATE_CALL_REQUIRED":
            subject, body = packet_call_required(c, decision)
            tag, act = "CALL-REQUIRED", "call_required"
        elif action == "ESCALATE_THIN_DEAL":
            subject, body = packet_thin_deal(c, v.derived)
            tag, act = "THIN-DEAL", "thin_deal"
        else:
            subject, body = packet_review(c, decision, v, d.get("reasoning_short", ""), decision["reply"]["body"] if decision["reply"]["body"].strip() else "", None)
            tag, act = "REVIEW", "review"
        record_escalation(c, verdict, tag=tag, subject=subject, packet=body, decision=decision, v=v, why=d.get("reasoning_short", "") or tag, intent=intent)
        if tag != "REVIEW":
            mark_human_only(st, c.key, now)
        if tag == "CALL-REQUIRED" and high_spread(v.derived):
            push_notify.send_push("A call is needed on a high-spread deal", "An agent wants a call before going further. The script is in your acquisitions inbox.",
                                  priority="high", dedup_key=f"call:{hashlib.sha1(c.key.encode()).hexdigest()[:20]}", category="call_required")
        log_event(st, now, rec, inb, intent, act, note=tag)
        return "ai_escalated"
    der = getattr(v, "derived", None)
    if der is not None and getattr(der, "their_number", None):          # the seller / agent stated a number: record it as a ratio, never the amount
        ask = _num(c.item.get("ask"))
        ratio = f"{float(der.their_number) / float(ask):.2f}" if ask else "?"
        tm.record("net_floor", event_ts=now, thread_key=tm.thread_key(_na().normalize_street((rec or {}).get("street") or ""), (rec or {}).get("canonical_property_id")), mailbox_id=inb.mailbox, state=(rec or {}).get("state"),
                  channel="email", detail=f"kind={getattr(der, 'their_kind', '')};ratio_to_ask={ratio}", dedupe=f"floor:{tm.mid_key(inb.message_id) or inb.uid}")
    # a reply
    text, numbers = v.rendered, v.numbers
    c.reply_kind = "ai_redraft" if c.redrafted else "ai"
    return _deliver(c, text, decision["reply"]["body"], numbers, action, intent, rng, verdict, decision=decision, v=v)


# -- sending what is due ---------------------------------------------------------------------------------------------------------------
LIVE_CANCEL_QUEUES = True
SENT_DECIDES = True                # v8.2.17: a sent scheduled reply records decision "ai_sent"
CANCEL_DECIDES = True              # v7.4: a cancelled scheduled draft records its own decision (pinned off for older fixtures)


def _cancel(item: dict[str, Any], why: str, *, io: Any, now: datetime, idx: an.ThreadIndex, st: dict[str, Any], key: str, out: dict[str, int], pending_key: str = "ai_pending") -> None:
    inb = an.inbound_from_approval({**item, "their": item.get("text", "")})
    rec = idx.relate(inb)
    # v7.3 (Dec 12, the Akron buyer's 9:12 message): in a live mode a cancelled draft was logged "queued_for_operator" but never queued, so
    # the message sat unanswered with no approval to act on. Only a newer message from them (handled on its own) drops it silently now.
    # an SMTP failure is never queued: an uncertain send is settled by the outbox against Gmail Sent, and an approval could send it twice
    queue_live = LIVE_CANCEL_QUEUES and rec is not None and not why.startswith("a newer message") and not re.search(r"(?i)smtp|outbox|ambiguous", why)
    if llm_mode() not in LIVE_MODES or queue_live:
        an.queue_for_approval(inb, an.Verdict("AMBIGUOUS", False, [why], item.get("text", "")), rec, io=io, now=now, mode="iron", state=(rec or {}).get("state"),
                              body_core=item.get("body") or None, extra={"action": item.get("action"), "intent": item.get("intent")})
    (st.get(pending_key) or {}).pop(key, None)
    log_event(st, now, rec, inb, str(item.get("intent") or "AMBIGUOUS"), "queued_for_operator", note=why)
    if CANCEL_DECIDES:                    # v7.4: the decision moves on, so [UNANSWERED] never says "scheduled" about a cancelled draft
        queued = llm_mode() not in LIVE_MODES or queue_live
        an.decided(st, inb.message_id, "ai_cancelled_queued" if queued else
                   ("superseded" if why.startswith("a newer message") else "ai_cancelled"), now)
    out["cancelled"] = out.get("cancelled", 0) + 1


# v7.0b (2026-12-11): a scheduled draft that fails its send-time checks is re-checked at most CHECK_FAILURE_LIMIT times, backing off
# CHECK_BACKOFF_MINUTES between tries, then parked: off the pending lane, into the approval queue, one [DRAFT-PARKED] alert, and no model
# call or redraft for that message again (until the operator runs --approvals reprocess). A queued reply failed "lacks a concrete next step"
# and was re-checked every few minutes all night.
CHECK_RETRY_CAP = True
CHECK_FAILURE_LIMIT = 3
CHECK_BACKOFF_MINUTES = (10, 30, 90)
SAFE_NEXT_STEP = "Thanks for the update. Please keep me posted on where the seller lands, and I'll respond the same day."
# 2026-12-12 (a Detroit deal: the agent wrote "won't go below 45k", the safe note asked "where the seller lands" and they had to answer "45k."
# again): when their message names a price, the safe note acknowledges it instead of asking for it.
SAFE_NUMBER_NOTED = ("Thanks, that's helpful. I'm going over the numbers with that in mind and will come back to you today. "
                     "Please send any repair or occupancy details the listing doesn't show.")
SAFE_DIRECT_OFFER_REPLY = ("Thanks for following up. I'm finalizing my comps and underwriting on the property now so I can send over a clear written cash number today. "
                           "What timeline works best for the seller to close as-is?")
SAFE_DIRECT_POF_REPLY = ("Thanks for following up. I'm pulling together the numbers and verification details on my end and will send our follow-up in writing today. "
                         "What closing timeline does the seller prefer?")
_PRICE_IN_TEXT = re.compile(r"\$\s?\d|\b\d{2,3}(?:\.\d)?\s?k\b|\b\d{2,3},\d{3}\b", re.I)
_DIRECT_OFFER_Q = re.compile(
    r"(?i)\b(?:what(?:'s| is| would be)? your offer|(?:do not|don't|didn't) see (?:an |your )?offer|"
    r"send (?:me |us )?(?:a |your )?(?:written )?offer|make (?:an |your )?offer)\b"
)
_DIRECT_POF_Q = re.compile(r"(?i)\b(?:proof of funds|pof)\b")


def safe_next_step(text: str) -> str:
    raw = str(text or "")
    if _DIRECT_POF_Q.search(raw):
        return SAFE_DIRECT_POF_REPLY
    if _DIRECT_OFFER_Q.search(raw):
        return SAFE_DIRECT_OFFER_REPLY
    return SAFE_NUMBER_NOTED if _PRICE_IN_TEXT.search(raw) else SAFE_NEXT_STEP
PARK_ALERT: Any = None                                                # tests: a callable(kind, entity, body); None = desk_alerts.emit


def parked(st: dict[str, Any], message_id: str | None) -> bool:
    return bool(message_id) and message_id in (st.get("parked_drafts") or {})


def _park(item: dict[str, Any], problems: list[str], *, io: Any, now: datetime, idx: an.ThreadIndex, st: dict[str, Any], key: str,
          out: dict[str, int]) -> None:
    """Retire a draft that keeps failing its checks: approval queue (any mode), one alert, no more re-checks or model calls."""
    inb = an.inbound_from_approval({**item, "their": item.get("text", "")})
    rec = idx.relate(inb)
    why = "; ".join(problems)[:300]
    mid = inb.message_id or str(inb.uid)
    (st.get("ai_pending") or {}).pop(key, None)
    book = st.setdefault("parked_drafts", {})
    cutoff = (now - timedelta(days=14)).astimezone(timezone.utc).isoformat()
    for k in [k for k, row in book.items() if str((row or {}).get("at") or "") < cutoff]:
        book.pop(k, None)
    book[mid] = {"at": now.astimezone(timezone.utc).isoformat(), "tries": int(item.get("check_failures") or 0), "why": why[:160]}
    try:
        an.queue_for_approval(inb, an.Verdict("AMBIGUOUS", False, [f"parked after {item.get('check_failures')} failed checks: {why}"], item.get("text", "")),
                              rec, io=io, now=now, mode="iron", state=(rec or {}).get("state"), body_core=item.get("body") or None,
                              extra={"action": item.get("action"), "intent": item.get("intent")})
    except Exception as exc:                                           # noqa: BLE001 - parking never depends on the queue write
        _na().log(f"park: approval queue write failed ({type(exc).__name__})")
    log_event(st, now, rec, inb, str(item.get("intent") or "AMBIGUOUS"), "draft_parked", note=why[:240])
    an.decided(st, inb.message_id, "ai_parked", now)
    out["parked"] = out.get("parked", 0) + 1
    street = str((rec or {}).get("street") or item.get("street") or "a thread")
    body = "\n".join([
        f"A drafted reply on {street} ({inb.mailbox}) failed its send-time checks {item.get('check_failures')} times and is parked. Nothing was sent.",
        f"Why: {why}",
        f"Message-ID: {mid}",
        "Answer it: python scripts/mail_hub.py --approvals list   (send / edit, or reprocess to let the engine try again).",
    ])
    emit = PARK_ALERT
    if emit is None:
        from engine import desk_alerts
        emit = desk_alerts.emit
    try:
        emit("DRAFT-PARKED", f"{street} {mid}", body)
    except Exception:                                                  # noqa: BLE001 - an alert failure never re-opens the loop
        _na().log("park: alert not sent")


def _commit_numbers(st: dict[str, Any], key: str, numbers: list[int], action: str, now: datetime) -> dict[str, Any]:
    """Claim the ladder state BEFORE SMTP (returns the previous value so a failed send can roll it back)."""
    book = st.setdefault("ai_ladder", {})
    prev = json.loads(json.dumps(book.get(key) or {}))
    ls = book.setdefault(key, {})
    ls["numbers_sent"] = [*ls.get("numbers_sent", []), *[int(n) for n in numbers if int(n) not in ls.get("numbers_sent", [])]]
    if action == "SEND_OPENING":
        ls["opening_sent"] = True
    if action == "SEND_BEST_AND_FINAL":
        ls["best_final_sent"] = True
    if action == "ASK_SELLER_NET":
        ls["asked_net"] = True
    if action == "ASK_FACTS":
        ls["asked_facts"] = True
    st.setdefault("ai_last_send", {})[key] = _na().utc_iso(now)
    return prev


def send_due(now: datetime, *, io: Any, st: dict[str, Any], st_main: dict[str, Any], idx: an.ThreadIndex, out: dict[str, int]) -> None:
    na = _na()
    sent_this_pass = 0
    for key, item in list((st.get("ai_pending") or {}).items()):
        due = na.parse_iso(item.get("send_after"))
        if due is None or due > now:
            continue
        if sent_this_pass and na.woke_recently(st_main, now):          # after a sleep the due replies go one per pass, never all at once
            break
        inb = an.inbound_from_approval({**item, "their": item.get("text", "")})
        rec = idx.relate(inb)
        if rec is None and hasattr(io, "thread_messages"):
            history = io.thread_messages(inb.mailbox, inb)
            sent_rows = [(m.date, m.recipients, m.subject, m.message_id) for m in history
                         if m.own or m.folder == "sent"]
            an._ingest_external_sent(idx, inb.mailbox, sent_rows, set(io.own_addresses()), [])
            rec = idx.relate(inb)
            if rec:
                an.enrich_manual_record(rec, history, [])
        if rec is None:
            _cancel(item, "the thread no longer matches a record", io=io, now=now, idx=idx, st=st, key=key, out=out)
            continue
        if HUMAN_ONLY_ALL_MODES and human_only_hit(st, key, rec):
            _cancel(item, "manual takeover: the operator answers this thread", io=io, now=now, idx=idx, st=st, key=key, out=out)
            out["human_only_held"] = out.get("human_only_held", 0) + 1
            continue
        if not na.reply_window_open(now):
            continue                                                   # wait for 8:00 AM (replies go 8 AM-8 PM ET, any day)
        numbers = [int(n) for n in item.get("numbers") or []]
        state = str(rec.get("state") or item.get("state") or "")
        if item.get("unlocked"):
            live_deals = deal_ledger.doc()["deals"]
            states = {live_deals.get(key, {}).get("state") for key in item["unlocked"]}
            if len(states) == 1 and None not in states:
                state = states.pop()
        mode = llm_mode()
        ok, why = auto_decision(mode, state, {"attorney_cleared": item.get("cleared"), "track": rec.get("track")}, bool(numbers) or "$" in item["body"])
        if not ok and not (mode in LIVE_MODES and item.get("action") == "CLARIFY_PROPERTY" and not state):
            _cancel(item, f"the engine's mode changed before this went out: {why}", io=io, now=now, idx=idx, st=st, key=key, out=out)
            continue
        try:
            newer = [m for m in io.fetch(inb.mailbox, "inbox", 2, relevant=lambda i: i["sender"] == inb.sender)
                     if m.human and m.message_id != inb.message_id and m.date > inb.date
                     and an.same_thread(inb, m)]
            own = set(io.own_addresses())
            answered = any(m[0] > inb.date and an.sent_matches(inb, m) for m in io.sent_messages(inb.mailbox) if set(m[1]) - own)
        except (OSError, imaplib.IMAP4.error):
            item["unreadable_attempts"] = int(item.get("unreadable_attempts") or 0) + 1
            item["send_after"] = na.utc_iso(now + timedelta(minutes=2))
            continue
        item.pop("unreadable_attempts", None)
        if newer:
            _cancel(item, "a newer message from them arrived before our delayed reply", io=io, now=now, idx=idx, st=st, key=key, out=out)
            continue
        if answered:
            st["ai_pending"].pop(key, None)
            out["cancelled"] = out.get("cancelled", 0) + 1             # the operator already answered by hand
            continue
        acct = io.account(inb.mailbox)
        if item.get("offer_letter"):
            deal_id, ident = item["offer_letter"]
            row = deal_ledger.doc()["deals"].get(deal_id, {}).get("offer_letters", {}).get(ident, {})
            if row.get("status") in {"sent", "reserved", "unknown", "duplicate"}:
                st["ai_pending"].pop(key, None)
                continue
            from engine import offer_letter as _ol                       # v8.1: one written offer per deal per 24 h, whatever the path
            deal_row = deal_ledger.doc()["deals"].get(deal_id, {})
            if _ol.DUPLICATE_GUARD and (dup := _ol.duplicate_letter(deal_row, ident, row, now)):
                _ol._update(deal_id, ident, status="duplicate", duplicate_of=dup)
                st["ai_pending"].pop(key, None)
                continue
        body = an.with_footer(item["body"], state=state, account=acct)
        track = "buyer_partner" if rec.get("track") == "partner" else "seller_agent"
        # a draft is re-checked at send time exactly as at draft time (a wall added later still applies)
        raw = item.get("raw_body") or item["body"]
        if not item.get("unlocked") and "?" in item["body"]:
            convo = thread_history(io, inb)
            known_deal = deal_ledger.doc()["deals"].get(deal_ledger.identifier(str(rec.get("street") or ""), state), {})
            known = {**(known_deal.get("facts") or {}), **{
                name: value for row in convo if row["from"] == "them"
                for name, value in deal_ledger.facts(row["text"]).items()
            }}
            reduced = distinct_questions(item["body"], convo, known)
            if reduced != item["body"]:
                if not closer_step(reduced):
                    _cancel(item, "questions already answered in this thread", io=io, now=now, idx=idx, st=st, key=key, out=out)
                    continue
                item["body"] = raw = reduced
                body = an.with_footer(reduced, state=state, account=acct)
        problems = []
        if an.close_courtesy_thread(inb, inb.text, rec, io, st):
            continue
        if not closer_step(item["body"]) and item.get("intent") not in {"UNDER_CONTRACT_OR_PENDING", "COURTESY_CLOSE"}:
            problems.append("the reply lacks a concrete next step")
        if _MEDIA_RECEIPT.search(raw):
            if "property_materials" not in item:
                try:
                    original = io.fetch(inb.mailbox, inb.folder, 2, only_uid=inb.uid, keep_data=True)
                    item["property_materials"] = any(m.message_id == inb.message_id and _has_property_materials(m, an.core_text(m.text))
                                                     for m in original)
                except (OSError, imaplib.IMAP4.error):
                    pass
            if not item.get("property_materials"):
                if an.short_courtesy(inb.text):
                    st["ai_pending"].pop(key, None)
                    continue
                problems.append("the latest reply contains no property materials")
        sources = [inb.text, *item.get("grounding", ())]
        if "grounding" not in item:
            sources.extend(m.get("text", "") for m in thread_history(io, inb))
        deal_row = (deal_ledger.doc()["deals"].get(deal_ledger.identifier(str(rec.get("street") or ""), str(rec.get("state") or "")), {})
                    if rec.get("street") else {})
        deal_facts = deal_row.get("facts") or {}
        if fact := zero_reask.reask(raw, sources, deal_facts, zero_reask.listing_text(deal_row)):     # v5.6: never ask for a fact the thread already gave
            problems.append(f"asks for a fact the thread already gave ({fact})")
        for gate in (grounding(item["body"], sources), v10_claims(raw),
                     v9_copy(raw, body, track=track, street=str(rec.get("street") or ""),
                             phone_ok=bool(item.get("allow_phone")) and all(m.group(0) == BUSINESS_PHONE for m in an._PHONE.finditer(raw)),
                             unlocked=bool(item.get("unlocked")))):
            if not gate[0]:
                problems.append(f"{gate[1]}: {gate[2]}")
        ls = (st.get("ai_ladder") or {}).get(key) or {}
        if numbers and len(ls.get("numbers_sent", [])) + len(numbers) > MAX_NUMBERS_PER_THREAD and item.get("action") != "RESTATE_LAST_NUMBER":
            problems.append("V7: more than two numbers on this thread")
        if numbers and ls.get("numbers_sent") and item.get("action") in ("SEND_OPENING", "SEND_BEST_AND_FINAL") and min(numbers) < max(ls["numbers_sent"]):
            problems.append("V7: a number lower than one already sent")
        if numbers and DISCLOSURE not in body:
            problems.append("the offer lost its non-binding disclosure")
        if item.get("allow_phone"):
            problems = [p for p in problems if "phone number" not in p]
        if track == "buyer_partner":
            from engine import photo_packer
            deals = deal_ledger.doc()["deals"]
            if any(not photo_packer.confirmed(deals.get(deal_id, {}), inb.sender) for deal_id in item.get("unlocked", ())):
                problems.append("buyer confirmation changed before dispatch")
            inb.cc = []
        if problems:
            log_event(st, now, rec, inb, str(item.get("intent") or ""), "draft_rejected", note="; ".join(problems)[:240])
            fails = item["check_failures"] = int(item.get("check_failures") or 0) + 1
            item["last_error"] = "; ".join(problems)[:240]
            if not CHECK_RETRY_CAP:                                    # pre-v7.0b: swap in the safe note, re-check in 2 minutes, forever
                safe = f"Hi {an.first_name(inb.sender_name)},\n\nThanks for the update. I'll follow up here if I have something useful to add."
                item.update(body=safe, raw_body=safe, numbers=[], action="SEND_PRICE_FREE_REPLY", attachments=[], terms=[], unlocked=[])
                item["send_after"] = na.utc_iso(now + timedelta(minutes=2))
                continue
            if fails >= CHECK_FAILURE_LIMIT:
                _park(item, problems, io=io, now=now, idx=idx, st=st, key=key, out=out)
                continue
            # v7.0b: the safe note itself carries a concrete next step (the old "I'll follow up here" note failed the closer-step check and
            # was re-checked every few minutes all night); the re-check backs off 10 / 30 minutes, then the draft is parked.
            known_d = deal_ledger.doc()["deals"].get(deal_ledger.identifier(str(rec.get("street") or ""), state), {})
            have_slots = {slot for slot, keys in conversation.FACT_KEYS.items() if any((known_d.get("facts") or {}).get(k) for k in keys)}
            online = listing_media.listing_has_photos(rec, known_d)
            step = (conversation.next_step(inb.sender, str(rec.get("street") or ""), now, known=have_slots, photos_online=online)
                    if any("already gave" in p or "question already answered" in p or "reask" in p or "duplicate" in p for p in problems)
                    else "") or safe_next_step(getattr(inb, 'core', '') or getattr(inb, 'text', '') or '')
            safe = f"Hi {an.first_name(inb.sender_name)},\n\n{step}"
            item.update(body=safe, raw_body=safe, numbers=[], action="SEND_PRICE_FREE_REPLY", attachments=[], terms=[], unlocked=[])
            item["send_after"] = na.utc_iso(now + timedelta(minutes=CHECK_BACKOFF_MINUTES[min(fails, len(CHECK_BACKOFF_MINUTES)) - 1]))
            continue
        st.setdefault("ai_turns", {})[key] = int((st.get("ai_turns") or {}).get(key) or 0) + 1       # claimed BEFORE SMTP: a crash can never double-send
        prev_last = (st.get("ai_last_send") or {}).get(key)
        prev = _commit_numbers(st, key, numbers, str(item.get("action") or ""), now)
        an.save_state(st)
        res = an.send_reply(inb, body, io=io, st=st_main, idx=idx, now=now, auto=True, scenario="AI_" + str(item.get("action") or item.get("intent") or "REPLY"), state=state,
                            price_ok=bool(numbers), phone_ok=bool(item.get("allow_phone")),
                            attachments=item.get("attachments"), unlocked=item.get("unlocked", ()), source=str(item.get("source") or ""))
        if (res.ambiguous or res.ok) and item.get("offer_letter"):
            from engine import offer_letter
            offer_letter.record_reply(*item["offer_letter"], res, inb.mailbox, now)
        if res.ambiguous or res.ok:
            if item.get("terms") and res.message_id:
                from engine import anthropic_dispo_brain
                anthropic_dispo_brain.remember_packet_terms(item["terms"], inb.sender, res.message_id, inb.mailbox)
        if res.duplicate:                                              # v8.2.9: an earlier pass sent it and crashed before saving: drop, keep claims
            st["ai_pending"].pop(key, None)
            log_event(st, now, rec, inb, str(item.get("intent") or ""), "already_sent", numbers=numbers, note=str(item.get("action") or ""))
            out["duplicate_held"] = out.get("duplicate_held", 0) + 1
            an.save_state(st)
            continue
        if res.ambiguous:                                              # it may be gone: keep every claim (turn, numbers), never send it again
            st["ai_pending"].pop(key, None)
            log_event(st, now, rec, inb, str(item.get("intent") or ""), "send_unconfirmed", numbers=numbers, note=str(item.get("action") or ""))
            an.save_state(st)
            continue
        if res.ok:
            if numbers and track == "seller_agent" and not item.get("offer_letter"):
                from engine import anthropic_dispo_brain, desk_state
                deal_id = deal_ledger.identifier(str(rec.get("street") or ""), state)
                if deal_id in deal_ledger.doc()["deals"]:
                    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
                        doc["deals"][deal_id].update(last_cash_offer=numbers[-1], offer_engaged=True, priority=0)
                    anthropic_dispo_brain.dispatch_metro_buyer_blast(deal_id, now)
            sent_this_pass += 1
            st["ai_pending"].pop(key, None)
            if SENT_DECIDES:               # v8.2.17: the decision says it went, so [UNANSWERED] never reads an old "ai_scheduled"
                an.decided(st, inb.message_id, "ai_sent", now)
            log_event(st, now, rec, inb, str(item.get("intent") or ""), "sent", numbers=numbers, note=str(item.get("action") or ""))
            out["auto_sent"] = out.get("auto_sent", 0) + 1
            out["ai_sent"] = out.get("ai_sent", 0) + 1
            if "sweep_sent" in out:
                out["sweep_sent"].add(inb.message_id)
            if item.get("unlocked") or item.get("intent") == "SELLER_ACCEPTED":
                alert_operator(io, "[HOT-DEAL-ACTION] " + inb.subject,
                               f"{inb.mailbox} | {inb.sender} | {res.message_id}\n"
                               + ("Buyer confirmed non-circumvention and received access details." if item.get("unlocked")
                                  else "Seller accepted the cash terms."))
            continue
        st["ai_turns"][key] = max(0, int(st["ai_turns"].get(key) or 1) - 1)
        st.setdefault("ai_ladder", {})[key] = prev
        if prev_last is None:
            (st.get("ai_last_send") or {}).pop(key, None)
        else:
            st["ai_last_send"][key] = prev_last
        item["tries"] = int(item.get("tries") or 0) + 1
        if res.retry and item["tries"] < an.MAX_PENDING_TRIES + 20:
            item["send_after"] = na.utc_iso(now + timedelta(minutes=2))
        else:
            if item.get("attachments") and any("attachment unavailable" in problem for problem in res.problems):
                item["attachments"] = []
                item["body"] = item["raw_body"] = re.sub(r" I.ve attached the available [^.]+\.", "", item["body"])
                item["send_after"] = na.utc_iso(now + timedelta(minutes=2))
                continue
            _cancel(item, "automatic send blocked: " + "; ".join(res.problems)[:300], io=io, now=now, idx=idx, st=st, key=key, out=out)


def run_followups(now: datetime, *, io: Any, st: dict[str, Any], st_main: dict[str, Any], idx: an.ThreadIndex, out: dict[str, int]) -> None:
    """The 7-day backup check-in: one short, price-free, code-written note, only when nobody has written since and the thread is still ours."""
    na = _na()
    for key, item in list((st.get("ai_followups") or {}).items()):
        due = na.parse_iso(item.get("due"))
        if due is None or due > now or not na.reply_window_open(now):
            continue
        inb = an.inbound_from_approval({**item, "their": ""})
        rec = idx.relate(inb)
        done = st["ai_followups"]
        if rec is None or key in (st.get("ai_human_only") or {}) or an.stopped(st_main, inb.sender):
            done.pop(key, None)
            continue
        own = set(io.own_addresses())
        newer = [m for m in io.fetch(inb.mailbox, "inbox", 8, relevant=lambda i: i["sender"] == inb.sender) if m.human and m.date > inb.date]
        sent_after = any(m[0] > inb.date + timedelta(hours=1) and inb.sender in m[1] for m in io.sent_messages(inb.mailbox, days=9) if (set(m[1]) - own))
        if newer or sent_after:
            done.pop(key, None)                                        # the conversation moved on without us: nothing to add
            continue
        first = an.first_name(inb.sender_name or rec.get("agent_name") or "")
        street = an.street_of(rec, inb)
        core = (f"Hi {first},\n\nChecking back on {street}. If the contract has fallen through, or the seller would still welcome a clean backup, I am still interested and can move quickly. "
                "Is it still available?")
        body = an.with_footer(core, state=str(rec.get("state") or ""), account=io.account(inb.mailbox))
        done.pop(key, None)                                            # claimed before SMTP: one check-in, ever
        an.save_state(st)
        res = an.send_reply(inb, body, io=io, st=st_main, idx=idx, now=now, auto=True, scenario="AI_BACKUP_CHECKIN", state=rec.get("state"))
        log_event(st, now, rec, inb, "UNDER_CONTRACT_OR_PENDING", "backup_checkin_sent" if res.ok else "backup_checkin_blocked", note="" if res.ok else "; ".join(res.problems)[:120])
        out["ai_followups"] = out.get("ai_followups", 0) + int(res.ok)


# -- the evening digest ------------------------------------------------------------------------------------------------------------------
def digest_text(st: dict[str, Any], now: datetime) -> tuple[str, str]:
    day = ac.et_day(now)
    ev = [e for e in st.get("ai_events") or [] if e.get("day") == day]
    by: dict[str, int] = {}
    for e in ev:
        by[e["action"]] = by.get(e["action"], 0) + 1
    rep = ac.budget_report(now)
    lines = [f"Evening executive status for {day}.", "", "COUNTS: " + (", ".join(f"{k} {v}" for k, v in sorted(by.items())) or "no autonomous activity today"),
             f"Mode: {llm_mode()}. API spend today ${rep['today_usd']:.2f} of ${rep['daily_cap_usd']:.2f}; sprint ${rep['sprint_usd']:.2f} of ${rep['sprint_cap_usd']:.2f} (credit expires {rep['credit_expires_et'][:10]}).", ""]
    need = [e for e in ev if e["action"] in ("ready_to_sign", "call_required", "thin_deal", "review", "queued_for_operator")]
    if need:
        lines.append("NEEDS YOU:")
        lines += [f"  - {e['street'] or '?'} ({e['mailbox']}): {e['action'].replace('_', ' ')}{(' - ' + e['note']) if e.get('note') else ''}" for e in need]
        lines.append("")
    try:                                                               # v6.2: the evening digest names the unanswered count and the reply headroom
        from engine import unanswered
        lines += unanswered.digest_lines(now) + ac.budget_lines(now) + [""]
    except Exception:                                                  # noqa: BLE001 - the digest still goes
        pass
    prog = [e for e in ev if e["action"] in ("sent", "reply_scheduled", "backup_checkin_sent")]
    if prog:
        lines.append("PROGRESSED:")
        lines += [f"  - {e['street'] or '?'} ({e['mailbox']}): {e['intent']} ({e['note']}){(' | ' + str(len(e['numbers'])) + ' number(s) stated') if e.get('numbers') else ''}" for e in prog]
    return f"[AI-DIGEST] {day}"[:120], "\n".join(lines)


def maybe_digest(now: datetime, *, io: Any, st: dict[str, Any]) -> bool:
    n = an._et(now)
    if (n.hour, n.minute) < DIGEST_AT or n.hour >= 21 or st.get("ai_digest_day") == ac.et_day(now):
        return False
    st["ai_digest_day"] = ac.et_day(now)
    try:
        from engine import desk_alerts
        desk_alerts.record("AI-DIGEST", ac.et_day(now), now=now)
    except Exception:                                                  # noqa: BLE001 - retried never, claimed already: a digest must not loop
        return False
    return True
