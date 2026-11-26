"""Send-time state gate for the Mac-local sender (scripts/national_autopilot.py), 2026-11-26.

The ingester (scripts/ingest_scout_batch.py) marks out-of-state deals human-only, but nothing downstream used to check: a queue file can
be edited, appended or restored from a backup at any time, so the sender asks again, at the moment of sending, with the rule written in
config/state_profiles.yaml under `send_gate:` (read the comment there first). Pure functions, standard library + PyYAML, no database.

    blocked_reason(state, kind, body, rules)  -> None when the e-mail may go, else the sentence that stops it

Two kinds of automated e-mail:
    "listing_inquiry"  a price-free availability question to a listing agent (and its one in-thread bump): low risk
    "buyer_marketing"  a note to a cash buyer / investor that markets deal flow (track "partner"): stricter

Fails closed: if the YAML cannot be read the built-in minimum (BUILTIN_*) applies.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "state_profiles.yaml"

BUILTIN_BLOCKED = frozenset({"NJ", "IL", "OK", "SC"})            # the minimum when the YAML is unreadable
BUILTIN_NOT_CLEARED = frozenset({"NC"})
LISTING_INQUIRY = "listing_inquiry"
BUYER_MARKETING = "buyer_marketing"
_NOT_A_STATE = {"", "US", "USA", "NATIONAL"}
_DOLLARS = re.compile(r"\$\s?\d")


@dataclass(frozen=True)
class Rules:
    blocked: frozenset[str] = BUILTIN_BLOCKED                    # nothing automated, either kind
    not_cleared: frozenset[str] = BUILTIN_NOT_CLEARED            # outreach_cleared: false (explicit): no buyer marketing
    profiled: frozenset[str] = field(default_factory=frozenset)  # states that have a profile at all
    unset: frozenset[str] = field(default_factory=frozenset)     # profiled states with no outreach_cleared line (allowed, "unreviewed")
    source: str = "builtin (config unreadable)"


def load_rules(path: Path | None = None) -> Rules:
    """Rules from `config/state_profiles.yaml`; the built-in minimum when it can't be read (fail closed)."""
    try:
        import yaml
        data = yaml.safe_load((path or CONFIG_PATH).read_text(encoding="utf-8"))
        states = data["states"]
        if not isinstance(states, dict) or not states:
            raise ValueError("no states")
        gate = data.get("send_gate") or {}
        blocked = {str(c).upper() for c in (gate.get("always_blocked_states") or [])}
        not_cleared: set[str] = set()
        unset: set[str] = set()
        for code, prof in states.items():
            code = str(code).upper()
            prof = prof or {}
            if prof.get("blocked_regulatory") is True:
                blocked.add(code)
            elif prof.get("outreach_cleared") is False:
                not_cleared.add(code)
            elif "outreach_cleared" not in prof or prof.get("outreach_cleared") is None:
                unset.add(code)
        return Rules(frozenset(blocked) | BUILTIN_BLOCKED, frozenset(not_cleared) | BUILTIN_NOT_CLEARED,
                     frozenset(str(c).upper() for c in states), frozenset(unset - blocked), "config/state_profiles.yaml")
    except Exception:                                            # noqa: BLE001 - an unreadable rule file must never open the gate
        return Rules()


def kind_of(item: dict[str, Any]) -> str:
    """Buyer-side marketing = the partner track; everything else (the deal track, a Touch 2 bump) is a listing-agent inquiry."""
    return BUYER_MARKETING if str(item.get("track") or "").lower() == "partner" else LISTING_INQUIRY


def norm_state(state: Any) -> str:
    return str(state or "").strip().upper()


def blocked_reason(state: Any, kind: str, body: str = "", rules: Rules | None = None) -> str | None:
    """None = this state may be mailed this kind of e-mail; otherwise why not. A state of "US" / empty is not a state: never blocked here."""
    rules = rules or load_rules()
    st = norm_state(state)
    if st in _NOT_A_STATE:
        return None
    if st in rules.blocked:
        return f"state gate: {st} is a blocked state (no automated e-mail of any kind)"
    if st in rules.not_cleared:
        if kind == BUYER_MARKETING:
            return f"state gate: {st} is not cleared for outreach (outreach_cleared: false): no buyer-side marketing"
        if _DOLLARS.search(body or ""):
            return f"state gate: {st} is not cleared for outreach: only a price-free listing inquiry may go, and this body carries a dollar amount"
    return None


def unreviewed(states: Any, rules: Rules | None = None) -> list[str]:
    """States being mailed with no explicit `outreach_cleared` (unset, or no profile at all): what the operator should look at."""
    rules = rules or load_rules()
    out = {norm_state(s) for s in states} - _NOT_A_STATE
    return sorted(s for s in out if s not in rules.blocked and s not in rules.not_cleared and (s in rules.unset or s not in rules.profiled))
