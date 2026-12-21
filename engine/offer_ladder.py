"""v5.9: one computed ceiling, one offer ladder and one self-audit for every outbound reply (text and e-mail).

Every number we put to the seller side comes from buyer_max:

  buyer_max = the best end-buyer exit on our own underwriting (flip, rental, flex), capped by what named cash buyers pay
              (cash_buyer_max) and, while a buyer has committed a number, by that number (buyer-first);
  ceiling   = buyer_max - FEE_FLOOR, never above the ask, the operator's ceiling or the operator's max offer;
  rungs     = opening (buyer_max - 15K, at most 90% of the ask), middle (buyer_max - 10K), final (= the ceiling); none above the ceiling.

`next_rung` is the lowest rung above every number already sent that the seller side has not turned down. `self_audit` reads a draft
against the thread before anything goes out and returns the problems (empty = it may go): a dollar figure above the ceiling or one they
rejected, a priced draft with no computed ceiling, a question we already asked or they already answered, a bare acknowledgment with no
next step, a claim of funds / funding partners we don't have, or any reply on a deal that is dead ("we don't work with wholesalers").
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

ROUND = 500
FEE_FLOOR = 1_000                     # = deal_ledger.FEE_FLOOR: the least the deal leaves us (v7.1: $1K, was $5K)
OPEN_FEE, MID_FEE = 15_000, 10_000
REVERSE_CAP = True                    # v7.1: deal["reverse"] (engine/reverse_wholesale) caps buyer_max at the lined-up buyer's number
MAX_OPEN_TO_ASK = 0.90
MIN_PRICE = 5_000                     # smaller dollar figures (EMD, fees, rents) are never a house price
# 2026-12-12 (operator, a Fort Wayne deal): a seller asking the buyer to pay title / closing comes off what we can pay, and a finished retail
# remodel gets no number until a buyer has bid on it.
BUYER_COSTS_CHECK = True
BUYER_CLOSING_ESTIMATE = {"IN": 2_250, "OH": 2_250, "MI": 2_250, "TX": 2_500, "TN": 2_250, "AL": 2_000, "WI": 2_250}
BUYER_CLOSING_DEFAULT = 2_500
EVIDENCE_CAP = True                   # v6.9: ceiling_evidence.cap on ask-only guesses (fixtures before v6.9 pin it off in tests/conftest.py)

NO_WHOLESALER = re.compile(
    r"(?i)\b(?:we|i|seller|the seller|my (?:seller|client)|they|owner)\s+(?:do(?:es)?n'?t|do(?:es)? not|won'?t|will not|"
    r"can'?t|cannot|are not|aren'?t|is not|isn'?t)\s+(?:work(?:ing)?|deal(?:ing)?|do(?:ing)? business)\s+with\s+wholesalers?\b|"
    r"\bno wholesal(?:ers?|ing|e)\b|\bnot (?:working|dealing) with wholesalers?\b|"
    r"\b(?:seller|owner|we)\s+(?:will not|won'?t|does not|doesn'?t)\s+(?:accept|consider|entertain)\s+(?:any\s+)?(?:offers? from\s+)?wholesal|"
    # v7.2 (Dec 11, 1591 Hyde Park: "are you a wholesaler? If so sellers not interested.")
    r"\bwholesal\w*\b[^.!?\n]{0,8}[?.!]?\s*if (?:so|yes|you are)\b[^.!?\n]{0,40}\bnot interested\b|"
    r"\bif (?:you(?:'re| are)|this is) (?:a )?wholesal\w*\b[^.!?\n]{0,40}\bnot interested\b")
REJECTS = re.compile(
    r"(?i)\b(?:too low|way low|not (?:even )?close|no(?:where)? near|won'?t (?:accept|take|work|consider)|will not (?:accept|work|take)|"
    r"(?:not|won'?t be) accept(?:ing|ed)?|(?:seller |they |she |he )?(?:declined?|rejected?|passe[sd]) (?:on )?(?:your|the|that) (?:offer|number)|"
    r"can'?t (?:do|accept|take|work with) (?:that|this|your)|counter(?:ed)?\b|firm (?:at|on)|insulting|lowball)")
OFFER_INVITED = re.compile(
    r"(?i)\b(?:(?:send|submit|make|write|put in|present|bring)(?: (?:me|us|over))? (?:an? |your |the )?(?:written |cash |best |highest )*offer|"
    r"open to (?:all |any |cash )?offers?|(?:cash|as-?is) (?:is|would be) (?:fine|ok(?:ay)?|good|great)|will (?:look at|consider|present) (?:any|all|your) offers?|"
    r"what(?:'s| is| would be)? your (?:offer|number|best)|accepting (?:cash )?offers)\b")
ASKS_ASIS_OFFER = re.compile(r"(?i)\b(?:open to|consider|entertain|interested in|take|accept)\b[^?.!]{0,40}\b(?:as-?is|cash)\b[^?.!]{0,25}\boffers?\b[^?.!]*\?")
FUNDS_CLAIM = re.compile(
    r"(?i)\bfunding partners?\b|\b(?:my|our) (?:funding|capital|money|financial|cash) (?:partners?|sources?|group)\b|"
    r"\b(?:have|has|with|got) (?:the )?(?:cash|funds|capital|money) (?:ready|on hand|available|in hand|lined up|in the bank)\b|"
    r"\bcash (?:on hand|in hand|in the bank)\b|\bfully funded\b|\bpre-?funded\b|\bproof of funds (?:is )?(?:attached|enclosed|ready|on file)\b|"
    r"\b(?:i|we) (?:have|hold) (?:verified )?proof of funds\b|\bour (?:own )?funds\b|\bbacked by (?:a |our )?(?:fund|lender|investors?)\b|"
    r"\b(?:my|our) (?:private |hard[- ]money )?lender\b|\binvestment (?:group|fund)\b|"
    # v6.0 item 16: never a letter we don't have
    r"\b(?:attached|enclosed|here) (?:is |are )?(?:the |my |our |a )?(?:proof of funds|pof|lender letter|funding letter|bank statement)\b|"
    r"\b(?:I'?ll|I will|we'?ll|we will|I can|I'?m) (?:send|attach|forward|get you|sending|attaching) (?:you )?(?:the |my |our |a )?"
    r"(?:proof of funds|pof|lender letter|funding letter|pre-?approval)\b")
NEXT_STEP = re.compile(
    r"(?i)\b(?:I(?:'ll| will) (?:send|have|follow up|get back|come back|be in touch|confirm|circle back|check back|reach out|text|email|e-mail|keep)|"
    r"(?:the |my )?(?:1-page |one-page )?(?:written )?offer is attached|attached is|please (?:send|share|confirm|let|keep|reply|forward)|"
    r"let me know|next step|keep me in mind)\b")
_DEPOSIT_WORDS = re.compile(r"(?i)\b(?:earnest|deposit|emd|fee|rent(?:al|s)?|per month|/mo|monthly|repair|rehab|tax(?:es)?|hoa|commission|credit|insurance|escrow|utilit)")
_DOLLAR = re.compile(r"\$\s?([\d,]+(?:\.\d+)?)\s*([kKmM])?\b|\b(\d{2,3}(?:\.\d)?)\s?[kK]\b")
_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")
_BARE_ACK = re.compile(r"(?i)^\s*(?:hi|hello|hey)?[^.!?\n]{0,30}?[,.!]?\s*(?:thanks?(?: you)?(?: so much| very much)?|thank you|got it|sounds good|understood|noted|perfect|great|ok(?:ay)?|will do|appreciate (?:it|you)|no problem)[.! ]*$")


def _amount(value: Any) -> float:
    try:
        return float(str(value if value is not None else 0).replace(",", "").replace("$", "") or 0)
    except (TypeError, ValueError):
        return 0.0


def floor_to(x: float, step: int = ROUND) -> int:
    import math
    return int(math.floor(round(x / step, 9)) * step)


@dataclass
class OfferLadder:
    buyer_max: int = 0
    ceiling: int = 0
    rungs: tuple[int, ...] = ()
    why: str = ""
    sources: dict[str, int] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.ceiling >= MIN_PRICE and bool(self.rungs)


def _rec_buyer_max(rec: dict[str, Any] | None) -> int:
    if not rec:
        return 0
    try:
        from engine import ai_negotiator
        ladder = ai_negotiator.price_ladder(ai_negotiator.ladder_inputs(rec, str(rec.get("state") or "")))
    except Exception:                                               # noqa: BLE001 - a record without numbers has no ladder
        return 0
    return int(ladder.buyer_max) if ladder.numbers_allowed and ladder.buyer_max > 0 else 0


def _memo_path():
    from engine import desk_state
    return desk_state.directory() / "buyer_max_solves.json"


def _ledger_deal(key: str) -> dict[str, Any]:
    try:
        from engine import deal_ledger
        return dict((deal_ledger.doc().get("deals") or {}).get(key) or {})
    except Exception:                                                  # noqa: BLE001
        return {}


def locked(key: str, buyer_max: float, deal: dict[str, Any] | None = None) -> int:
    """v6.2 step 3d (Springdale, Dec 9: $96,500 texted right after $35-45K was turned down): once a number has gone out on a deal, a new solve may
    lower the buyer max but never raise it. Returns the buyer max to use."""
    from engine import deal_ledger
    new = int(_amount(buyer_max))
    deal = deal if deal is not None else _ledger_deal(key)
    old = remembered(key) or int(_amount(deal.get("buyer_max")))
    if old and new > old and (deal_ledger.offers_made(deal) or deal_ledger.rejected_prices(deal)):
        return old
    return new


def remember(key: str, buyer_max: float, deal: dict[str, Any] | None = None) -> int:
    """The buyer max a sender just solved for this deal (key = deal_ledger.identifier): the self-audit's ceiling uses that same number.
    Locked (see `locked`): after a number went out it can only go down. Returns the number kept."""
    if not key or not buyer_max or buyer_max <= 0:
        return int(_amount(buyer_max))
    from datetime import datetime, timezone
    from engine import desk_state
    keep = locked(key, buyer_max, deal)
    try:
        with desk_state.edit(_memo_path(), {"solves": {}}) as doc:
            doc.setdefault("solves", {})[key] = {"buyer_max": int(keep), "at": datetime.now(timezone.utc).isoformat()}
    except Exception:                                                  # noqa: BLE001 - the audit then falls back to the stored underwriting
        pass
    return keep


def remembered(key: str) -> int:
    if not key:
        return 0
    from engine import desk_state
    try:
        return int(_amount(((desk_state.read(_memo_path(), {"solves": {}}).get("solves") or {}).get(key) or {}).get("buyer_max")))
    except Exception:                                                  # noqa: BLE001
        return 0


def buyer_paid_fees(deal: dict[str, Any] | None) -> int:
    """v7.3: the estimated closing / title / double-close costs the seller side pushes onto us (the end buyer won't pay them twice): the
    state's buyer closing estimate when the seller asked the buyer to pay closing, plus any explicit estimate on record ("buyer_paid_fees")."""
    deal = deal or {}
    facts = deal.get("facts") or {}
    cost = 0
    if facts.get("buyer_pays_closing") or deal.get("buyer_pays_closing"):
        cost += BUYER_CLOSING_ESTIMATE.get(str(deal.get("state") or "").upper(), BUYER_CLOSING_DEFAULT)
    cost += int(_amount(facts.get("buyer_paid_fees") or deal.get("buyer_paid_fees")))
    return max(0, cost)


def net_spread(gross_buyer_max: float, offer: float, fees: float) -> int:
    """v7.3 hard rule: net spread = buyer ceiling - our offer - estimated buyer-paid fees. A seller-side number must leave >= FEE_FLOOR."""
    return int(gross_buyer_max - offer - fees)


def compute(deal: dict[str, Any] | None = None, rec: dict[str, Any] | None = None, *, key: str = "") -> OfferLadder:
    """The ceiling and the rungs for one deal (the deal ledger's underwriting) and / or one queue record (its ARV ladder).
    A buyer max the sender itself solved for this deal (`remember`) wins: that is the number its counter came from."""
    from engine import deal_ledger
    deal = deal or {}
    sources: dict[str, int] = {}
    key = key or str(deal.get("id") or "")
    if (solved := remembered(key)) or (solved := int(_amount(deal.get("buyer_max")))):
        sources["solve"] = solved                                     # the sender's own solve (ai_negotiator / sms_negotiator counters)
        if SOLVE_CAPPED_BY_UNDERWRITING and (under := int(deal_ledger.ceiling(deal))) and under < solved:
            sources["underwriting"] = under                           # v8.2.8: a stale or inflated solve never outranks the underwriting
    else:
        if under := int(deal_ledger.ceiling(deal)):
            sources["underwriting"] = under
        if from_rec := _rec_buyer_max(rec):
            sources["record"] = from_rec
    if not sources:
        return OfferLadder(why="no underwriting: no buyer max, so no number may be stated")
    if STRICT_COMMIT and deal.get("require_buyer_commitment") and not committed_with_pof(deal):
        # v8.2: a deal flagged for strict buyer verification never states a number until a buyer committed in writing with proof of funds
        return OfferLadder(why="strict buyer verification: no written buyer commitment with proof of funds on file")
    under_doc = deal.get("underwriting") if isinstance(deal.get("underwriting"), dict) else {}
    if VISION_BLOCK and under_doc.get("ceiling_needs_vision_check") and not deal_ledger.best_buyer_number(deal):
        return OfferLadder(why="the underwriting flags this ceiling for a vision / sanity check: no number until a buyer commits one",
                           sources=sources)
    buyer_max = min(sources.values())                                # two estimates of one exit: the lower one governs
    for name, value in (("cash_buyer_max", (deal.get("underwriting") or {}).get("cash_buyer_max")), ("cash_buyer_max", deal.get("cash_buyer_max")),
                       ("cash_buyer_max", (rec or {}).get("cash_buyer_max"))):
        if (v := int(_amount(value))) > 0:
            buyer_max = min(buyer_max, v)
            sources[name] = v
    if STRICT_COMMIT and deal.get("require_buyer_commitment") and (best := committed_with_pof(deal)) < buyer_max:
        buyer_max = best                                             # v8.2: strict deals never promise more than the committed POF buyer
        sources["committed_buyer_pof"] = best
    if deal_ledger.BUYER_FIRST and (best := deal_ledger.best_buyer_number(deal)):
        buyer_max = min(buyer_max, best)                             # a committed buyer number caps what we may promise the seller
        sources["committed_buyer"] = best
    elif EVIDENCE_CAP and isinstance(deal.get("underwriting"), dict):
        from engine import ceiling_evidence                          # v6.9: an ask-only guess never promises more than 75% of the ask
        if (capped := int(ceiling_evidence.cap(deal, buyer_max))) < buyer_max:
            buyer_max = capped
            sources["ask_guess_cap"] = capped
    if REVERSE_CAP and isinstance(deal.get("reverse"), dict) and deal["reverse"].get("lined_up"):
        if 0 < (stated := int(_amount(deal["reverse"].get("buyer_price")))) < buyer_max:
            buyer_max = stated                                       # v7.1: a locked buy box's stated number caps what the seller hears
            sources["stated_buyer_box"] = stated
    if BUYER_COSTS_CHECK:
        under = deal.get("underwriting") if isinstance(deal.get("underwriting"), dict) else {}
        if (deal.get("retail") or under.get("retail")) and "committed_buyer" not in sources:
            return OfferLadder(buyer_max=int(buyer_max), why="a finished retail remodel: no number until a buyer has bid on it",
                               sources=sources)
        if cost := buyer_paid_fees(deal):
            buyer_max -= cost                                        # their closing / title costs come out of what the end buyer leaves us
            sources["buyer_paid_closing"] = -cost
    limits = [buyer_max - FEE_FLOOR]
    ask = 0.0
    for src in (deal, rec or {}):
        for key in ("operator_ceiling", "operator_max_offer"):
            if (v := _amount(src.get(key))) > 0:
                limits.append(v)
        ask = ask or _amount(src.get("ask"))
    if ask > 0:
        limits.append(ask)
    ceiling = floor_to(min(limits))
    if ceiling < MIN_PRICE:
        return OfferLadder(buyer_max=buyer_max, why="the ceiling is under $5,000: no number", sources=sources)
    opening = floor_to(min(buyer_max - OPEN_FEE, MAX_OPEN_TO_ASK * ask if ask else buyer_max, ceiling))
    middle = floor_to(min(buyer_max - MID_FEE, ceiling))
    fees = -int(sources.get("buyer_paid_closing") or 0)
    gross = buyer_max + fees                                         # what the end buyer pays before the costs pushed onto us
    rungs = tuple(sorted({r for r in (opening, middle, ceiling)
                          if MIN_PRICE <= r <= ceiling and net_spread(gross, r, fees) >= FEE_FLOOR}))   # v7.3: hard-coded, never bypassed
    return OfferLadder(buyer_max=int(buyer_max), ceiling=ceiling, rungs=rungs, sources=sources)


def rejected(deal: dict[str, Any] | None) -> set[int]:
    from engine import deal_ledger
    return deal_ledger.rejected_prices(deal or {})


NO_RAISE_WITHOUT_COUNTER = True   # v8.1 ($110K -> $115K with no seller counter): a higher number only after they countered or said no


def seller_moved(deal: dict[str, Any], floor: int, turned_down: set[int] | None = None) -> bool:
    """The seller side answered our latest number: they turned it (or a higher one) down, or stated a number of their own above it."""
    from engine import deal_ledger
    turned_down = rejected(deal) if turned_down is None else turned_down
    if any(v >= floor for v in turned_down):
        return True
    stated = [_amount((deal.get("facts") or {}).get("price_floor")), _amount(deal.get("seller_floor")), _amount(deal.get("last_counter_amount"))]
    return any(v > floor for v in stated if v) or bool(deal_ledger.rejected_prices(deal) & {floor})


def next_rung(deal: dict[str, Any] | None, rec: dict[str, Any] | None = None, *, key: str = "") -> int | None:
    """The next number we may state: the lowest rung above everything already sent that they have not turned down; None = no number."""
    from engine import deal_ledger
    deal = deal or {}
    ladder = compute(deal, rec, key=key)
    if not ladder.ok or deal.get("stage") == "DEAD":
        return None
    sent = deal_ledger.offers_made(deal)
    turned_down = rejected(deal)
    floor = max(sent, default=0)
    if NO_RAISE_WITHOUT_COUNTER and floor and not seller_moved(deal, floor, turned_down):
        return floor if floor <= max(ladder.rungs, default=0) else None   # v8.1: restate our number, never raise it on our own
    for rung in ladder.rungs:
        if rung > floor and rung not in turned_down and rung > max(turned_down, default=0):
            return rung
    return None


OFFER_CONTEXT = True        # v6.8: a comp / sold / ARV / list / their figure is never "our number" (fixtures before v6.8 pin it off)
# 2026-12-10: AUTO-LOI tripped on a draft that cited "$188,000" (nearby renovated sales) against a $96,500 ceiling: a figure we quote
# from the market or from them is not a number we propose.
_NOT_OURS_BEFORE = re.compile(
    r"(?i)\b(?:list(?:ed|ing)?(?: price)?|asking(?: price)?|ask(?:ing)? (?:is|was|of)|priced? (?:at|is)|comps?|comparables?|sold|sales?|"
    r"resale|arv|after[- ]repair(?: value)?|renovated|rehabbed|flipped|appraised|appraisal|assessed|assessment|value[ds]?|worth|"
    r"estimate[ds]?|zestimate|their (?:number|price|counter|ask)|seller'?s? (?:number|price|counter|ask|net|floor)|your (?:number|price|counter)|"
    r"countered|counter(?:-offer)? (?:of|at|is)|payoff|pay off|owe[ds]?|mortgage|lien|wants?|needs? to net|bottom line|"
    r"(?:they|seller|owner)(?: is| are)? (?:at|asking|holding))\b[^$\d]{0,30}$")
_NOT_OURS_AFTER = re.compile(r"(?i)^\s*(?:\)|,)?\s*(?:arv|after[- ]repair|list(?:ing)? price|asking|in (?:comps|sales)|comps?\b|"
                             r"(?:was|is) (?:the )?(?:list|ask|arv)|resale|retail)")
_OURS_BEFORE = re.compile(r"(?i)\b(?:offer(?:ing)?|pay|my (?:number|price|best|max)|cash (?:price|offer)|i (?:can|could) do|consider|"
                          r"purchase price|best and final|ceiling|revised|puts? me at|i'?m at|comes (?:out )?to)\b[^$\d]{0,30}$")


def not_ours(sentence: str, start: int, end: int) -> bool:
    """A dollar figure in our draft that we quote (comps, sold, ARV, list / ask, their number, a payoff), not one we propose."""
    before = sentence[max(0, start - 60): start]
    if _OURS_BEFORE.search(before):
        ours_at = _OURS_BEFORE.search(before).start()
        theirs = _NOT_OURS_BEFORE.search(before)
        return bool(theirs and theirs.start() > ours_at)
    return bool(_NOT_OURS_BEFORE.search(before) or _NOT_OURS_AFTER.search(sentence[end: end + 30]))


def stated_prices(body: str) -> set[int]:
    """Dollar figures in our draft that read as a house price (deposits, fees, rents, repairs and taxes are left out; v6.8: so are the
    comp / sold / ARV / list figures and their own numbers we quote back)."""
    out: set[int] = set()
    for sentence in _SENT_SPLIT.split(body or ""):
        for m in _DOLLAR.finditer(sentence):
            if _DEPOSIT_WORDS.search(sentence[max(0, m.start() - 40): m.end() + 40]):
                continue
            if OFFER_CONTEXT and not_ours(sentence, m.start(), m.end()):
                continue
            if m.group(1):
                v = _amount(m.group(1)) * {"k": 1_000, "m": 1_000_000}.get((m.group(2) or "").lower(), 1)
            else:
                v = _amount(m.group(3)) * 1_000
            if v >= MIN_PRICE:
                out.add(int(round(v)))
    return out


def _their_numbers(texts: Iterable[str]) -> set[int]:
    from engine import ai_negotiator
    out: set[int] = set()
    for text in texts:
        try:
            out |= ai_negotiator.money_candidates(text or "")
        except Exception:                                            # noqa: BLE001
            out |= stated_prices(text or "")
    return out


def _norm(q: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", q.lower()))


def _questions(text: str) -> list[str]:
    return [q.strip() for q in re.findall(r"[^.!?\n]*\?", text or "") if q.strip()]


def repeated_questions(body: str, ours: Iterable[str]) -> list[str]:
    """Questions in the draft we already asked in this thread (same words, or nearly)."""
    before = [_norm(q) for text in ours for q in _questions(text)]
    out = []
    for q in _questions(body):
        n = _norm(q)
        if n and any(n == b or difflib.SequenceMatcher(None, n, b).ratio() >= 0.82 for b in before):
            out.append(q)
    return out


def bare_ack(body: str) -> bool:
    """A reply that only acknowledges: no question and no next step (every reply asks one next-step question or gives the next step)."""
    from engine import ai_negotiator
    text = ai_negotiator.strip_greeting(body) if hasattr(ai_negotiator, "strip_greeting") else body
    core = re.split(r"\n[ \t]*(?:--|best(?: regards)?|thanks|thank you|regards|sincerely|cheers)[ \t]*[,!.]?[ \t]*(?:\n|$)",
                    (text or "").strip(), maxsplit=1, flags=re.I)[0]
    if _questions(core) or NEXT_STEP.search(core) or ai_negotiator.closer_step(core):
        return False
    return True


def dead_reason(deal: dict[str, Any] | None, theirs: Iterable[str]) -> str:
    deal = deal or {}                                                 # a sold / under-contract deal may still get its one backup note
    if deal.get("no_wholesalers") or any(NO_WHOLESALER.search(t or "") for t in theirs):
        return "they don't work with wholesalers: the deal is dead"
    return ""


# v6.0 item 14: "My offer stays at $X" restates our number in a polite hold; it is not a new offer, so the number they turned down may be named
# (the ceiling check still applies).
HOLD = re.compile(r"(?i)\b(?:my|our) (?:offer|number) stays at \$")
NEXT_RUNG_CHECK = True                 # v6.2 step 3d; fixtures written before it pin it off (conftest _pre_v62_defaults)


STRICT_COMMIT = True                   # v8.2; conftest pins it off for fixtures written before v8.2
# v8.2.8 (Dec 18, a deal with ARV $110K and flex buyer max $85,800 read a stale solve of $215,386, ceiling $214,000): a remembered solve
# no longer hides the underwriting; the lower one governs. A ceiling the underwriting flags for a vision / sanity check states no number
# until a buyer has committed one. Older fixtures pin both off in tests/conftest.py.
SOLVE_CAPPED_BY_UNDERWRITING = True
VISION_BLOCK = True


def committed_with_pof(deal: dict[str, Any]) -> int:
    """The best committed buyer number whose buyer confirmed non-circumvention AND has proof of funds on file (0 = none)."""
    best = 0
    for b in (deal.get("buyers") or {}).values():
        if not isinstance(b, dict) or b.get("withdrawn") or not b.get("anti_circumvention_confirmed"):
            continue
        if not (b.get("pof_on_file") or b.get("pof_verified") or b.get("pof_received_at")):
            continue
        best = max(best, int(_amount(b.get("committed_price"))))
    return best


def self_audit(body: str, *, deal: dict[str, Any] | None = None, rec: dict[str, Any] | None = None, ours: Iterable[str] = (),
               theirs: Iterable[str] = (), price_check: bool = True, ack_check: bool = True, key: str = "",
               record: bool = True) -> list[str]:
    """The problems with a seller-side draft, read against the whole thread; [] = it may go."""
    deal = deal or {}
    ours, theirs = [t for t in ours if t], [t for t in theirs if t]
    problems: list[str] = []
    if why := dead_reason(deal, theirs):
        problems.append(why)
    if FUNDS_CLAIM.search(body or ""):
        problems.append("claims funds or a funding partner we don't have")
    from engine import offer_letter as _ol                             # v8.1b: never "the written offer will follow" once it is in their inbox
    if deal and _ol.WRITTEN_OFFER_OUT and _ol.NOT_SENT_CLAIM.search(body or "") and _ol.written_offer_out(deal):
        problems.append("says the written offer is not sent or still coming, but it is already in their inbox")
    if price_check:
        quoted = _their_numbers(theirs)
        from engine import deal_ledger as _dl                          # their own number quoted back is not our offer, unless it is one of
        ours_or_rejected = set(_dl.offers_made(deal)) | rejected(deal)  # ours (sent / turned down): v6.2 step 3d
        ours_prices = {p for p in stated_prices(body) if p not in quoted or p in ours_or_rejected}
        if ours_prices:
            if any(_dl.buyer_first_block(deal, p) for p in ours_prices):
                problems.append("seller price lacks a funded exit, deposit coverage or net margin")
            ladder = compute(deal, rec, key=key)
            turned_down = rejected(deal)
            if not ladder.ok:
                problems.append("states a price with no computed ceiling (" + (ladder.why or "no buyer max") + ")")
            elif (over := [p for p in ours_prices if p > ladder.ceiling]):
                problems.append(f"states ${max(over):,} above the ceiling ${ladder.ceiling:,} (buyer max ${ladder.buyer_max:,})")
            if ladder.ok:                                              # v7.3: the net spread is checked on every stated number too
                fees = -int(ladder.sources.get("buyer_paid_closing") or 0)
                if thin := [p for p in ours_prices if net_spread(ladder.buyer_max + fees, p, fees) < FEE_FLOOR]:
                    problems.append(f"states ${max(thin):,}: net spread under ${FEE_FLOOR:,} after ${fees:,} buyer-paid fees")
            if (back := sorted(ours_prices & turned_down)) and not HOLD.search(body or ""):
                problems.append(f"re-sends ${back[0]:,}, a number they already turned down")
            if ladder.ok and NEXT_RUNG_CHECK:                         # v6.2 step 3d: never past the next rung, never under a rejected number
                from engine import deal_ledger
                sent = set(deal_ledger.offers_made(deal))
                fresh = {p for p in ours_prices if p not in sent}
                rung = next_rung(deal, rec, key=key)
                if fresh and rung is None and not HOLD.search(body or ""):
                    problems.append(f"states ${max(fresh):,} but no rung is left (every rung was sent or turned down)")
                elif rung is not None and (jump := [p for p in fresh if p > rung]):
                    problems.append(f"states ${max(jump):,}, past the next rung ${rung:,}")
                if turned_down and (low := [p for p in fresh if p <= max(turned_down)]) and not HOLD.search(body or ""):
                    problems.append(f"states ${max(low):,} after they turned down ${max(turned_down):,}")
    if rep := repeated_questions(body, ours):
        problems.append("asks again: " + rep[0][:80])
    if any(OFFER_INVITED.search(t) for t in theirs) and ASKS_ASIS_OFFER.search(body or ""):
        problems.append("asks if they're open to an as-is offer after they already invited one")
    if ack_check and bare_ack(body):
        problems.append("bare acknowledgment: no next-step question or next step")
    try:                                                             # v6.0 item 4: AUTO_LOI's clock and trip
        from engine import kill_switches
        if record:                                                   # v6.8: an operator's own draft (sms_send) never trips AUTO-LOI
            kill_switches.note_audit(problems)
    except Exception:                                                # noqa: BLE001
        pass
    return problems


def _phone10(value: Any) -> str:
    n = re.sub(r"\D", "", str(value or ""))
    return n[-10:] if len(n) in (10, 11) else ""


def seller_side_phones(deal: dict[str, Any] | None) -> set[str]:
    """The listing agent's and the seller's numbers on the deal (10 digits)."""
    deal = deal or {}
    keys = ("agent_phone", "seller_phone", "listing_agent_phone", "owner_phone")
    return {p for p in {_phone10(deal.get(k)) for k in keys} | {_phone10((deal.get("facts") or {}).get(k)) for k in keys} if p}


def buyer_side(deal: dict[str, Any] | None, phone: str = "", email: str = "", *, registry: Iterable[dict[str, Any]] = ()) -> bool:
    """v7.3: the recipient is a BUYER on this deal (deal["buyers"] keyed by phone / e-mail, a buyer row's phone, or the buyer registry) and
    not the seller side. A buyer price is checked against our contract price, never against the seller-side ceiling."""
    deal = deal or {}
    ten, mail = _phone10(phone), str(email or "").strip().lower()
    if ten and ten in seller_side_phones(deal):
        return False
    if mail and mail == str(deal.get("agent_email") or "").strip().lower():
        return False
    for key, row in (deal.get("buyers") or {}).items():
        row = row if isinstance(row, dict) else {}
        if ten and ten in {_phone10(key), _phone10(row.get("phone"))}:
            return True
        if mail and mail in {str(key).strip().lower(), str(row.get("email") or "").strip().lower()}:
            return True
    for row in registry:
        if ten and _phone10(row.get("phone")) == ten or mail and str(row.get("email") or "").strip().lower() == mail:
            return True
    return False


def buyer_audit(body: str, *, deal: dict[str, Any] | None = None) -> list[str]:
    """v7.3 (Dec 12, Hamilton: a $103,000 buyer text on a $95,000 contract was refused as "above the ceiling $100,500"): the problems with a
    BUYER-side draft. A price to a buyer is what they pay us; it must leave at least FEE_FLOOR over our seller-side contract price (or, with no
    contract, over our last written number). Funds claims and dead deals stop it like any draft."""
    deal = deal or {}
    problems: list[str] = []
    if deal.get("stage") in ("DEAD",) or deal.get("no_wholesalers"):
        problems.append("the deal is dead / no-wholesaler")
    if FUNDS_CLAIM.search(body or ""):
        problems.append("claims funds or a funding partner we don't have")
    prices = stated_prices(body)
    if prices:
        from engine import deal_ledger, dispo_ladder
        base = dispo_ladder.contract_price(deal) or max(deal_ledger.offers_made(deal) or [0])
        # with no seller-side number on file there is nothing to protect yet (a pre-contract teaser band); figures under half the base are a
        # rehab / repair estimate, never the buyer's price
        if base and (low := [p for p in prices if base * 0.5 <= p < base + FEE_FLOOR]):
            problems.append(f"buyer price ${min(low):,} leaves under the ${FEE_FLOOR:,} fee floor over our ${int(base):,}")
    return problems


def record_rejection(deal: dict[str, Any], text: str, message_id: str) -> int | None:
    """A seller-side no after our number: that number goes on the deal's rejected list for good. Returns the number recorded."""
    from engine import deal_ledger
    made = deal_ledger.offers_made(deal)
    if not made or not REJECTS.search(text or "") or OFFER_INVITED.search(text or "") and not re.search(r"(?i)too low|not close|counter", text or ""):
        return None
    if re.search(r"(?i)\b(?:accept(?:ed)?|we have a deal|agreed?|works for (?:us|the seller))\b", text or "") and not re.search(
            r"(?i)\b(?:not|won'?t|can'?t|never) (?:be )?accept", text or ""):
        return None
    value = int(_amount(deal.get("last_cash_offer")) or max(made))
    deal.setdefault("rejected_offers", {}).setdefault(message_id or f"r{len(deal.get('rejected_offers') or {})}", value)
    return value
