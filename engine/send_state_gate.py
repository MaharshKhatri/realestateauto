"""Send-time state gate for the Mac-local sender (scripts/national_autopilot.py), 2026-11-26 / 2026-11-27.

The ingester (scripts/ingest_scout_batch.py) marks out-of-state deals human-only, but nothing downstream used to check: a queue file can be edited,
appended or restored from a backup at any time, so the sender asks again, at the moment of sending, with the rule written in
config/state_profiles.yaml under `send_gate:` (read the comment there first). Pure functions, standard library + PyYAML, no database.

    blocked_reason(state, kind, body, rules, zip=, city=)  -> None when the e-mail may go, else the sentence that stops it

Two kinds of automated e-mail:
    "listing_inquiry"  a price-free availability question to a listing agent (and its one in-thread bump): low risk
    "buyer_marketing"  a note to a cash buyer / investor that markets deal flow (track "partner"): stricter

EVERY state is explicit and fails closed (2026-11-27): a state may be mailed only when `send_gate.states` has a COMPLETE entry for it (a status, the date
it was reviewed, the basis, at least one source). A state with no entry, or an incomplete one, is refused, and so is every state when the rule file
cannot be read. Adding a market is `python scripts/state_gate.py --add XX ...`; it refuses to write an entry that has no basis or source.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "state_profiles.yaml"

BUILTIN_BLOCKED = frozenset({"NJ", "IL", "OK", "SC"})            # always refused, whatever the file says
LISTING_INQUIRY = "listing_inquiry"
BUYER_MARKETING = "buyer_marketing"
NAME_WINDOW = 400                                                # the legal name must sit this close after the sentence (the disclosure block)
STATUSES = ("allowed", "inquiry_only", "blocked")
ADD_MARKER = "    # --- new states go above this line (python scripts/state_gate.py --add XX --status ... --basis ... --source ...) ---"
_NOT_A_STATE = {"", "US", "USA", "NATIONAL"}
_DOLLARS = re.compile(r"\$\s?\d")
_CODE = re.compile(r"[A-Z]{2}")


@dataclass(frozen=True)
class Disclosure:
    """A statutory sentence one state requires in an automated e-mail, with the legal name that must accompany it."""
    sentence: str
    legal_name: str
    kinds: tuple[str, ...] = (LISTING_INQUIRY, BUYER_MARKETING)
    citation: str = ""
    exempt_classes: tuple[str, ...] = ()                         # item property_class values the sentence is not required for (Indiana: commercial, land)


BUILTIN_REQUIRED = {"IN": Disclosure("This solicitation is not from a licensed real estate professional.", "Maharsh Khatri",
                                     (LISTING_INQUIRY, BUYER_MARKETING), "IC 32-21-16.5-4 (HEA 1068, 2024)")}


@dataclass(frozen=True)
class StateEntry:
    """What the operator decided about one state, and the evidence for it."""
    status: str = "blocked"                                      # allowed (both kinds) | inquiry_only (listing inquiries only) | blocked
    reviewed: str = ""                                           # YYYY-MM-DD the evidence was read
    basis: str = ""                                              # one or two sentences: what was read and why this state is clean for these e-mails
    sources: tuple[str, ...] = ()                                # statute / agency page / file the basis rests on
    attorney: str = "pending"                                    # "cleared" once a licensed attorney in that state has agreed
    deny_zip_prefixes: tuple[str, ...] = ()                      # ZIP prefixes inside the state that are NOT clean (e.g. a city with its own license)
    deny_cities: tuple[str, ...] = ()
    no_property_marketing: bool = False                          # buyer e-mails may not name an uncontracted property: no street address, price or photo (FL, MI, KS, TX)
    forbidden_words: tuple[str, ...] = ()                        # a word no e-mail to this state may contain (Kansas: "option", K.S.A. 58-3035)
    require_zip_prefixes: tuple[str, ...] = ()                   # an item with a ZIP outside these prefixes is refused (Kansas: 66 / 67, never the Missouri side)
    requires_item_clearance: bool = False                        # FL / KS: even a price-free listing inquiry goes only when the item carries `attorney_cleared: true` (or attorney: cleared)
    principal_deal_limit: dict = field(default_factory=dict)     # MI / WI: the rolling-window count of principal deals (engine.mi_deal_counter / wi_deal_counter); at a limit nothing new goes

    def problems(self) -> list[str]:
        out = []
        if self.status not in STATUSES:
            out.append(f"status must be one of {', '.join(STATUSES)}")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", self.reviewed or ""):
            out.append("reviewed must be a date (YYYY-MM-DD)")
        if len((self.basis or "").strip()) < 20:
            out.append("basis must say what was read and why the state is clean (20+ characters)")
        if not self.sources:
            out.append("at least one source (statute, agency page or file) is required")
        return out


@dataclass(frozen=True)
class Rules:
    blocked: frozenset[str] = BUILTIN_BLOCKED                    # nothing automated, either kind
    not_cleared: frozenset[str] = frozenset()                    # inquiry_only / outreach_cleared: false: no buyer marketing
    profiled: frozenset[str] = field(default_factory=frozenset)  # states that have a profile at all
    unset: frozenset[str] = field(default_factory=frozenset)     # profiled states with no outreach_cleared line (informational)
    source: str = "builtin (config unreadable)"
    required: dict[str, Disclosure] = field(default_factory=lambda: dict(BUILTIN_REQUIRED))   # state -> the sentence its e-mails must carry
    entries: dict[str, StateEntry] = field(default_factory=dict)                               # state -> its explicit, evidenced decision
    readable: bool = False                                       # False: the file could not be read, so NO state may be mailed


def _tuple(v: Any) -> tuple[str, ...]:
    if v is None:
        return ()
    return tuple(str(x).strip() for x in (v if isinstance(v, (list, tuple)) else [v]) if str(x).strip())


def parse_entry(d: Any) -> StateEntry:
    d = d or {}
    return StateEntry(status=str(d.get("status") or "blocked").strip().lower(), reviewed=str(d.get("reviewed") or "").strip(), basis=str(d.get("basis") or "").strip(),
                      sources=_tuple(d.get("sources") if d.get("sources") is not None else d.get("source")), attorney=str(d.get("attorney") or "pending").strip().lower(),
                      deny_zip_prefixes=_tuple(d.get("deny_zip_prefixes")), deny_cities=tuple(c.lower() for c in _tuple(d.get("deny_cities"))),
                      no_property_marketing=bool(d.get("no_property_marketing")), forbidden_words=tuple(w.lower() for w in _tuple(d.get("forbidden_words"))),
                      require_zip_prefixes=_tuple(d.get("require_zip_prefixes")), requires_item_clearance=bool(d.get("requires_item_clearance")),
                      principal_deal_limit=dict(d.get("principal_deal_limit") or {}) if isinstance(d.get("principal_deal_limit"), dict) else {})


def load_rules(path: Path | None = None) -> Rules:
    """Rules from `config/state_profiles.yaml`; when it can't be read NOTHING may be mailed (`readable=False`): the gate fails closed."""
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
        entries: dict[str, StateEntry] = {}
        for code, raw in (gate.get("states") or {}).items():
            code = str(code).strip().upper()
            if _CODE.fullmatch(code):
                entries[code] = parse_entry(raw)
        required = dict(BUILTIN_REQUIRED)                         # the built-in Indiana rule can be tightened by the file, never dropped
        for code, d in (gate.get("required_disclosures") or {}).items():
            sentence, name = str(d.get("sentence") or "").strip(), str(d.get("legal_name") or "").strip()
            if sentence and name:
                kinds = tuple(k for k in (d.get("kinds") or (LISTING_INQUIRY, BUYER_MARKETING)) if k in (LISTING_INQUIRY, BUYER_MARKETING))
                required[str(code).upper()] = Disclosure(sentence, name, kinds or (LISTING_INQUIRY, BUYER_MARKETING), str(d.get("citation") or ""), _tuple(d.get("exempt_classes")))
        for code, raw in (gate.get("states") or {}).items():       # a state entry may carry its own disclosure
            disc = (raw or {}).get("disclosure")
            if isinstance(disc, dict) and disc.get("sentence") and disc.get("legal_name"):
                kinds = tuple(k for k in (disc.get("kinds") or (LISTING_INQUIRY, BUYER_MARKETING)) if k in (LISTING_INQUIRY, BUYER_MARKETING))
                required[str(code).upper()] = Disclosure(str(disc["sentence"]).strip(), str(disc["legal_name"]).strip(), kinds or (LISTING_INQUIRY, BUYER_MARKETING),
                                                         str(disc.get("citation") or ""))
        not_cleared |= {c for c, e in entries.items() if e.status == "inquiry_only"}
        blocked |= {c for c, e in entries.items() if e.status == "blocked"}
        return Rules(frozenset(blocked) | BUILTIN_BLOCKED, frozenset(not_cleared), frozenset(str(c).upper() for c in states), frozenset(unset - blocked),
                     "config/state_profiles.yaml", required, entries, True)
    except Exception:                                            # noqa: BLE001 - an unreadable rule file must never open the gate
        return Rules()


def kind_of(item: dict[str, Any]) -> str:
    """Buyer-side marketing = the partner track; everything else (the deal track, a Touch 2 bump) is a listing-agent inquiry."""
    return BUYER_MARKETING if str(item.get("track") or "").lower() == "partner" else LISTING_INQUIRY


def norm_state(state: Any) -> str:
    return str(state or "").strip().upper()


def disclosure_problem(state: Any, kind: str, body: str, rules: Rules | None = None, property_class: str = "") -> str | None:
    """None when the state needs no disclosure for this kind, or `body` carries it; else what is missing. The check is on the text that will
    reach SMTP: the sentence EXACTLY, and the legal name within NAME_WINDOW characters after it (a name in the signature alone is not enough)."""
    rules = rules or load_rules()
    st = norm_state(state)
    rule = rules.required.get(st)
    if rule is None or kind not in rule.kinds or (property_class and str(property_class).lower() in rule.exempt_classes):
        return None
    text = body or ""
    at = text.find(rule.sentence)
    if at < 0:
        return f'state gate: {st} requires the sentence "{rule.sentence}" in this e-mail ({rule.citation or "state law"}); it is missing'
    if rule.legal_name not in text[at:at + len(rule.sentence) + NAME_WINDOW]:
        return f'state gate: {st} requires the legal name "{rule.legal_name}" with the disclosure ({rule.citation or "state law"}); it is missing'
    return None


def protected_texts(rules: Rules | None = None) -> list[str]:
    """Statutory text no footer cleaner may ever delete: each required sentence and the solicitor / expected-purchaser lines."""
    rules = rules or load_rules()
    return [d.sentence for d in rules.required.values()] + ["Solicitor:", "Expected purchaser"]


def disclosure_lines(state: Any, rules: Rules | None = None) -> list[str]:
    """The two lines to put above the postal address for a state that requires the sentence (empty for any other state)."""
    rules = rules or load_rules()
    rule = rules.required.get(norm_state(state))
    if rule is None:
        return []
    return [rule.sentence, f"Solicitor: {rule.legal_name}. Expected purchaser of any house offered to me: {rule.legal_name}."]


_STREET_ADDR = re.compile(r"\b\d{1,6}\s+(?:[NSEW]\.?\s+)?(?:[A-Za-z0-9'.-]+\s+){1,3}"
                         r"(?:St|Street|Ave|Avenue|Rd|Road|Dr|Drive|Ln|Lane|Blvd|Boulevard|Ct|Court|Pl|Place|Way|Ter|Terrace|Cir|Circle|Hwy|Pkwy)\b\.?")
_PRICE_WORDS = re.compile(r"(?i)\$\s?\d|\b\d{2,3}\s?k\b|\b\d{1,3},\d{3}\b|\b(?:listed|asking|list price|purchase price|price of)\b")
_PHOTO_WORDS = re.compile(r"(?i)\b(?:photos?|pictures?|images?|zillow|realtor\.com|redfin|mls\b|listing link)")
_POSTAL_LINE = re.compile(r"\b[A-Z]{2}\s+\d{5}\b")                 # the operator's own postal line ("Iselin, NJ 08830") is not a property


def names_a_property(body: str) -> bool:
    """Does the e-mail name a specific property (a street address, or a photo / listing reference)? A price BAND alone does not (a partner note may carry one)."""
    text = "\n".join(ln for ln in (body or "").splitlines() if not _POSTAL_LINE.search(ln))
    return bool(_STREET_ADDR.search(text) or _PHOTO_WORDS.search(text))


def property_marketing_problem(body: str) -> str | None:
    """Why a buyer e-mail names an uncontracted property: a street address, a price or a photo / listing reference (the postal footer line is ignored)."""
    text = "\n".join(ln for ln in (body or "").splitlines() if not _POSTAL_LINE.search(ln))
    if _STREET_ADDR.search(text):
        return "a street address"
    if _PRICE_WORDS.search(text):
        return "a price"
    if _PHOTO_WORDS.search(text):
        return "a photo or listing reference"
    return None


def blocked_reason(state: Any, kind: str, body: str = "", rules: Rules | None = None, *, zip: str = "", city: str = "", property_class: str = "",
                   item_cleared: bool = False, counter_path: Path | None = None, today: Any = None) -> str | None:
    """None = this state (and, when the entry names them, this ZIP / city) may be mailed this kind of e-mail; otherwise why not. "US" / empty is not a state."""
    rules = rules or load_rules()
    st = norm_state(state)
    if st in _NOT_A_STATE:
        # FAIL CLOSED (operator P0, 2026-12-01): an empty / missing / generic "US" state can't be cleared against any state's rule, so nothing property-specific may go. A listing
        # inquiry always names a house; buyer marketing is allowed only while it names no property (a national buyer with no home state), exactly as before.
        if kind == BUYER_MARKETING and not names_a_property(body):
            return None
        return ('state gate: the item has no real state (empty, missing or generic "US"), so no state rule can clear property-specific outreach: '
                "set the item's state (two-letter code) before it can go")
    if not rules.readable:
        return "state gate: the state rule file (config/state_profiles.yaml) could not be read: no state may be mailed until it is fixed"
    if st in rules.blocked:
        return f"state gate: {st} is a blocked state (no automated e-mail of any kind)"
    if kind != BUYER_MARKETING:
        from engine.outreach_policy import matrix, seller_allowed
        if st in matrix()["effective_blocks"] and not seller_allowed(st, today):
            return f"state gate: {st} is a blocked state as of {matrix()['effective_blocks'][st]}"
    entry = rules.entries.get(st)
    if entry is None:
        return (f"state gate: {st} has no entry in send_gate.states: it is refused until the operator adds it "
                f"(python scripts/state_gate.py --add {st} --status allowed --basis \"...\" --source <statute or page>)")
    problems = entry.problems()
    if problems:
        return f"state gate: the send_gate entry for {st} is incomplete ({'; '.join(problems)}): it is refused until fixed"
    zp = str(zip or "").strip()
    if zp and entry.require_zip_prefixes and not any(zp.startswith(p) for p in entry.require_zip_prefixes):
        return f"state gate: ZIP {zp} is not a {st} ZIP ({st} entry: require_zip_prefixes {', '.join(entry.require_zip_prefixes)}): the other side of the state line is refused"
    if zp and any(zp.startswith(p) for p in entry.deny_zip_prefixes):
        return f"state gate: ZIP {zp} in {st} is not cleared ({st} entry: deny_zip_prefixes)"
    if city and str(city).strip().lower() in entry.deny_cities:
        return f"state gate: {str(city).strip().title()} ({st}) is not cleared ({st} entry: deny_cities)"
    if entry.principal_deal_limit:                              # MI / WI: a tracked count of principal deals; at a limit no new outreach of either kind
        from engine import mi_deal_counter, wi_deal_counter
        counter = {"MI": mi_deal_counter, "WI": wi_deal_counter}.get(st)
        if counter is None:                                     # a limit configured for a state with no counter module can't be checked: fail closed
            return f"state gate: {st} has a principal_deal_limit but no counter module is wired for it: refused until one is"
        why = counter.limit_problem(entry.principal_deal_limit, path=counter_path, today=today)
        if why:
            return f"state gate: {st}: {why}"
    if entry.requires_item_clearance and kind != BUYER_MARKETING and entry.attorney != "cleared" and item_cleared is not True:
        return (f"state gate: {st} needs explicit attorney clearance before any deal e-mail goes: set attorney_cleared: true on the item (or attorney: cleared on the "
                f"{st} entry) once a licensed {st} attorney has agreed in writing")
    if st in rules.not_cleared:
        if kind == BUYER_MARKETING:
            return f"state gate: {st} is inquiry-only (not cleared for outreach): no buyer-side marketing"
        if _DOLLARS.search(body or ""):
            return f"state gate: {st} is inquiry-only (not cleared for outreach): only a price-free listing inquiry may go, and this body carries a dollar amount"
    low = (body or "").lower()
    for word in entry.forbidden_words:
        if re.search(rf"\b{re.escape(word)}s?\b", low):
            return f'state gate: {st} e-mails may not contain the word "{word}" ({st} entry: forbidden_words)'
    if entry.no_property_marketing and kind == BUYER_MARKETING:
        why = property_marketing_problem(body)
        if why:
            return f"state gate: {st} buyer e-mails may not name an uncontracted property ({why}): only a pure buy-box question may go"
    return disclosure_problem(st, kind, body, rules, property_class)


def unreviewed(states: Any, rules: Rules | None = None) -> list[str]:
    """States being mailed whose entry has no licensed-attorney clearance yet (`attorney: pending`): what the operator should look at."""
    rules = rules or load_rules()
    out = {norm_state(s) for s in states} - _NOT_A_STATE
    return sorted(s for s in out if s not in rules.blocked and (rules.entries.get(s) is None or rules.entries[s].attorney != "cleared"))


def render_entry(code: str, entry: StateEntry, disclosure: Disclosure | None = None) -> str:
    """The YAML text of one entry (4-space indent under `send_gate.states`)."""
    q = lambda s: '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'          # noqa: E731
    lines = [f"    {code}:", f"      status: {entry.status}", f"      reviewed: {entry.reviewed}", f"      attorney: {entry.attorney}", f"      basis: {q(entry.basis)}",
             "      sources:"] + [f"        - {q(s)}" for s in entry.sources]
    if entry.deny_zip_prefixes:
        lines.append("      deny_zip_prefixes: [" + ", ".join(q(p) for p in entry.deny_zip_prefixes) + "]")
    if entry.deny_cities:
        lines.append("      deny_cities: [" + ", ".join(q(c) for c in entry.deny_cities) + "]")
    if entry.no_property_marketing:
        lines.append("      no_property_marketing: true")
    if entry.forbidden_words:
        lines.append("      forbidden_words: [" + ", ".join(q(w) for w in entry.forbidden_words) + "]")
    if entry.require_zip_prefixes:
        lines.append("      require_zip_prefixes: [" + ", ".join(q(p) for p in entry.require_zip_prefixes) + "]")
    if entry.requires_item_clearance:
        lines.append("      requires_item_clearance: true")
    if entry.principal_deal_limit:
        lines.append("      principal_deal_limit: {" + ", ".join(f"{k}: {q(v) if isinstance(v, str) else v}" for k, v in entry.principal_deal_limit.items()) + "}")
    if disclosure:
        lines += ["      disclosure:", f"        sentence: {q(disclosure.sentence)}", f"        legal_name: {q(disclosure.legal_name)}",
                  "        kinds: [" + ", ".join(disclosure.kinds) + "]", f"        citation: {q(disclosure.citation)}"]
    return "\n".join(lines) + "\n"


def write_entry(code: str, entry: StateEntry, *, path: Path | None = None, replace: bool = False, disclosure: Disclosure | None = None) -> str:
    """Add (or with `replace`, replace) one state's entry in the YAML, above the ADD_MARKER line. Validates first, re-reads the file afterwards and restores it
    byte for byte if the result does not load with exactly this entry. Returns a one-line description. Raises ValueError with the reason otherwise."""
    code = norm_state(code)
    if not _CODE.fullmatch(code):
        raise ValueError(f"{code!r} is not a two-letter state code")
    bad = entry.problems()
    if bad:
        raise ValueError("; ".join(bad))
    path = path or CONFIG_PATH
    original = path.read_text(encoding="utf-8")
    if ADD_MARKER not in original:
        raise ValueError("the add-marker line is missing from the YAML: add the entry by hand")
    existing = re.search(rf"(?m)^    {code}:[ \t]*\n(?:^ {{6}}.*\n)*", original)
    if existing and not replace:
        raise ValueError(f"{code} already has an entry: use --replace to change it")
    text = original
    if existing:
        text = text[:existing.start()] + text[existing.end():]
    text = text.replace(ADD_MARKER, render_entry(code, entry, disclosure) + ADD_MARKER, 1)
    path.write_text(text, encoding="utf-8")
    loaded = load_rules(path)
    got = loaded.entries.get(code)
    if not loaded.readable or got is None or got.status != entry.status or got.problems():
        path.write_text(original, encoding="utf-8")
        raise ValueError("the YAML did not load with that entry: nothing was changed")
    return f"{code}: {entry.status} (reviewed {entry.reviewed}, attorney {entry.attorney}); {len(entry.sources)} source(s)"
