"""v5.8 item 1: money safety for an operator with $1,000 of cash. Nothing here signs, wires or binds anything.

a. Terms. Every priced offer or contract must name "Buyer and/or assigns" (or a designated entity) and a 10-business-day inspection
   contingency with a full refund (`terms_problem`). A seller form that forbids assignment (`NO_ASSIGNMENT`) is never auto-sent: the deal is
   flagged no_assignment and the operator gets one [APPROVE-CONTRACT] "double close only" mail (`flag_no_assignment`).
b. EMD cap. The earnest money owed on every accepted, unclosed deal stays at or under EMD_CAP_USD (env, default 1000). An acceptance that
   would go over it is answered with a request to make the deposit due at the end of the inspection period, or paid by the assignee, and
   the operator gets one [EMD-CAP] mail (`record_acceptance`). A deferred deposit is not counted against the cash cap: it is due only once
   a buyer is assigned or the deal is cancelled inside inspection.
c. Auto-cancel. On inspection business day 8, an escrow with no buyer commitment and non-refundable deposit gets the written cancellation
   and refund request to the listing agent and the title company (`engine.emd_tracker.check`, through `send_cancellation` here).

State: state/money_safety.json (git-ignored), keyed by an opaque deal id (never an address).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import datetime, timedelta
from typing import Any

from engine import desk_state

LOGGER = logging.getLogger(__name__)
EMD_CAP_DEFAULT = 1000.0
EARNEST_BREAK, EARNEST_UNDER, EARNEST_FROM = 150_000, 250.0, 250.0   # operator 2026-12-10: $250 refundable on every deal      # = scripts/contract_packet_builder.earnest_money (parity test)

ASSIGNS_LINE = "Buyer: Maharsh Khatri and/or assigns."
INSPECTION_LINE = ("Inspection: a 10-business-day inspection contingency; if Buyer cancels within it, the earnest money is refunded "
                   "to Buyer in full.")
EMD_NORMAL = "The earnest money goes to the title company within 3 business days of the signed agreement."
EMD_DEFERRED = ("One request on the earnest money: could we make it due at the end of the 10-business-day inspection period "
                "(or paid by my assignee at assignment) rather than within 3 days of signing?")

_ASSIGNS = re.compile(r"\band\s*/\s*or\s+(?:its\s+|his\s+|her\s+)?assigns\b", re.I)
_INSPECTION = re.compile(r"\b(?:10|ten)[- ]business[- ]days?\b[^.\n]{0,80}\binspection|\binspection\b[^.\n]{0,80}\b(?:10|ten)[- ]business[- ]days?\b", re.I)
_REFUND = re.compile(r"\b(?:full(?:y)?\s+refund(?:ed|able)?|refunded\s+(?:to\s+buyer\s+)?in\s+full|100%\s+refundable|full\s+refund)\b", re.I)
NO_ASSIGNMENT = re.compile(
    r"\b(?:no\s+assignments?|assignments?\s+(?:is\s+|are\s+)?(?:not\s+(?:permitted|allowed|accepted)|prohibited)|"
    r"(?:not|non)[- ]assignable|may\s+not\s+(?:be\s+)?assign(?:ed)?|cannot\s+(?:be\s+)?assign(?:ed)?|"
    r"no\s+wholesal(?:ers?|ing)|will\s+not\s+(?:accept|allow)\s+(?:an?\s+)?assignment)\b", re.I)


ACCEPTED = re.compile(
    r"\b(?:(?:seller|sellers|they|we|client|owner|owners)\s+(?:has\s+|have\s+|will\s+)?accept(?:s|ed)?\b(?:\s+(?:your|the)\s+(?:cash\s+)?offer)?|"
    r"accept(?:ed)?\s+your\s+(?:cash\s+)?offer|(?:we|you)\s+have\s+a\s+deal|(?:your\s+)?offer\s+(?:is|was|has\s+been)\s+accepted)", re.I)
_NOT_ACCEPT = re.compile(r"\b(?:not|n't|never|if|unless|would|might|may|another|other\s+(?:buyer|offer)|someone\s+else|highest|backup)\b", re.I)


def accepts(text: str) -> bool:
    """The seller side accepted our number ("The seller accepted your offer", "We have a deal"); never conditional / negated /
    another buyer's offer."""
    for part in re.split(r"[.!?\n]", str(text or "")):
        if ACCEPTED.search(part) and not _NOT_ACCEPT.search(part):
            return True
    return False


# v8.2.13 (2026-12-18, a Lansing listing: "the seller will accept $71,000 ... not in the $50,000s" was read as an acceptance of our
# $53,000 and the deal went to buyer marketing as accepted at $53,000): one reading of a seller-side "accept" sentence with five outcomes.
#   counter       : the sentence names a number that is not one of ours ("will accept $71,000") -> their number, never our acceptance
#   conditional   : our number, but "willing to", "subject to", "pending", "once ...", a proof-of-funds / walkthrough / written-offer ask
#   accepted      : our number (or no number) accepted plainly ("The seller accepted your offer", "We have a deal")
#   executed_claim: the text SAYS everyone signed ("fully executed", "signed by all parties"); a text never executes a contract by itself
#   none          : anything else (another buyer's offer, a backup, a question, a hypothetical)
ACCEPTANCE_STRICT = os.environ.get("ACCEPTANCE_STRICT", "on").strip().lower() not in ("0", "off", "false", "no")
WILLING = re.compile(r"\b(?:seller|sellers|they|client|owner|owners|we)\s+(?:is|are|would be|will be)\s+willing\s+to\s+accept\b", re.I)
CONDITIONAL = re.compile(
    r"\b(?:willing to|subject to|pending|contingent|provided (?:that|we|you)|once (?:we|they|i|you|she|he)|as long as|so long as|"
    r"(?:with|send(?: over)?|provide|need(?:s)?(?: to see)?|request(?:s|ed|ing)?|require(?:s|d)?)\s+(?:a\s+|your\s+|the\s+)?"
    r"(?:proof of funds|pof|written offer|walk ?through|signed (?:offer|contract)|pre-?approval)|"
    r"non-?binding|in writing|on paper|before (?:we|they) (?:sign|go under contract))\b", re.I)
EXECUTED = re.compile(r"\b(?:fully (?:executed|signed)|signed by (?:all|both) parties|(?:all|both) parties (?:have )?signed|"
                      r"executed (?:contract|agreement|purchase agreement))\b", re.I)
_EXEC_PENDING = re.compile(r"\b(?:once|when|after|before|until|if|need|needs|waiting)\b", re.I)
_QUESTION = re.compile(r"\?|\b(?:if|unless|whether)\b", re.I)
_MONEY = re.compile(r"\$\s*(\d[\d,]*(?:\.\d+)?)\s*([kK])?\b|\b(\d{2,3}(?:\.\d)?)\s*[kK]\b|\b(\d{2,3},\d{3})\b")


def _amounts(part: str) -> list[int]:
    out = []
    for m in _MONEY.finditer(part):
        if m.group(1):
            raw, k = m.group(1), m.group(2)
        elif m.group(3):
            raw, k = m.group(3), "k"
        else:
            raw, k = m.group(4), ""
        try:
            value = float(raw.replace(",", ""))
        except ValueError:
            continue
        value = value * 1000 if (k or value < 1000) else value
        if 5_000 <= value <= 5_000_000:
            out.append(int(value))
    return out


def _ours(amount: int, offers: list[int]) -> bool:
    return any(abs(amount - o) <= max(500, 0.01 * o) for o in offers if o)


def acceptance(text: str, offers: list[int] | None = None) -> dict[str, Any]:
    """{"kind": counter | conditional | accepted | executed_claim | none, "price": int | None, "evidence": the sentence}."""
    offers = [int(o) for o in (offers or []) if o]
    body = str(text or "")
    result: dict[str, Any] = {"kind": "none", "price": None, "evidence": ""}
    for part in re.split(r"(?<=[.!?])\s+|\n", body):
        hit = ACCEPTED.search(part) or WILLING.search(part) or re.search(r"\b(?:would|will|can|could)\s+(?:accept|take|do)\b", part, re.I)
        if not hit:
            continue
        after = _amounts(part[hit.start():])
        named = after[0] if after else None
        if named is not None and not _ours(named, offers) and not _QUESTION.search(part) \
                and not re.search(r"\b(?:another|other (?:buyer|offer)|someone else|backup)\b", part, re.I):
            return {"kind": "counter", "price": named, "evidence": part.strip()[:200]}
        if not (ACCEPTED.search(part) or WILLING.search(part)) or _NOT_ACCEPT.search(part):
            continue
        price = named or (offers[-1] if offers else None)
        if WILLING.search(part) or CONDITIONAL.search(part) or CONDITIONAL.search(body):
            return {"kind": "conditional", "price": price, "evidence": part.strip()[:200]}
        if result["kind"] == "none":
            result = {"kind": "accepted", "price": price, "evidence": part.strip()[:200]}
    if result["kind"] == "none":
        for part in re.split(r"(?<=[.!?])\s+|\n", body):
            if EXECUTED.search(part) and not _EXEC_PENDING.search(part) and "?" not in part:
                result = {"kind": "executed_claim", "price": None, "evidence": part.strip()[:200]}
                break
    return result


def cap() -> float:
    try:
        return float(os.environ.get("EMD_CAP_USD") or EMD_CAP_DEFAULT)
    except ValueError:
        return EMD_CAP_DEFAULT


def emd_for(price: float) -> float:
    return EARNEST_UNDER if float(price or 0) < EARNEST_BREAK else EARNEST_FROM


# -- a. terms ------------------------------------------------------------------------------------------------------------------------------
def terms_problem(text: str, *, entity: str = "") -> str:
    """"" when the offer / contract text carries both protections; else the missing one."""
    text = str(text or "")
    if not (_ASSIGNS.search(text) or entity and entity.casefold() in text.casefold()):
        return "missing_buyer_and_or_assigns"
    if not (_INSPECTION.search(text) and _REFUND.search(text)):
        return "missing_10_business_day_inspection_with_full_refund"
    return ""


def forbids_assignment(text: str) -> bool:
    for part in re.split(r"[.!?\n]", str(text or "")):
        if NO_ASSIGNMENT.search(part) and not re.search(r"\b(?:if|unless|whether|can you|could you|do you)\b", part, re.I):
            return True
    return False


QUIET_UNTIL_ACCEPTED = True   # v6.8: the [APPROVE-CONTRACT] double-close mail waits for a seller acceptance


def flag_no_assignment(deal_id: str, label: str, words: str = "") -> bool:
    """One [APPROVE-CONTRACT] mail per deal: the seller side forbids assignment, so the deal is a double close only, by hand."""
    from engine import desk_alerts
    body = (f"{label}: the seller side forbids assignment" + (f' ("{words.strip()[:300]}")' if words else "") + ".\n\n"
            "DOUBLE CLOSE ONLY. Nothing was sent and nothing will be sent by itself on this deal. If you go ahead, line up "
            "transactional funding and an investor-friendly title company for two closings; never assign this contract.")
    try:
        return bool(desk_alerts.emit("APPROVE-CONTRACT", f"{label}: double close only", body))
    except Exception:                                                # noqa: BLE001 - an alert never stops the desk
        LOGGER.warning("double-close alert failed for %s", deal_id)
        return False


# -- b. the EMD cap ------------------------------------------------------------------------------------------------------------------------
def _path():
    return desk_state.directory() / "money_safety.json"


def doc() -> dict[str, Any]:
    return desk_state.read(_path(), {"acceptances": {}})


def _key(deal_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_:.-]", "", str(deal_id))[:64] or hashlib.sha256(str(deal_id).encode()).hexdigest()[:16]


def _escrows_at_risk(skip: set[str]) -> float:
    """v6.0 item 7: deposits already wired on open contracts (engine/emd_tracker) that no acceptance row covers. An unreadable escrow
    ledger counts as the whole cap (fail closed: a new deposit is deferred)."""
    try:
        from engine import emd_tracker
        rows = emd_tracker.load().get("active_escrows", [])
    except Exception:                                                # noqa: BLE001
        return cap()
    return sum(float(e.get("amount") or 0) for e in rows
               if _key(e.get("deal") or e.get("id") or "") not in skip and not e.get("cancellation_sent_at"))


def emd_owed(data: dict[str, Any] | None = None, *, exclude: str = "") -> float:
    """Cash earnest money at risk across every open contract: accepted, unclosed deals whose deposit is not deferred, plus open escrows
    that no acceptance row covers."""
    data = data or doc()
    rows = data["acceptances"]
    owed = sum(float(a.get("emd") or 0) for k, a in rows.items() if k != exclude and not a.get("closed") and not a.get("deferred"))
    return owed + _escrows_at_risk(set(rows) | {exclude})


def would_exceed(price: float, *, exclude: str = "") -> bool:
    """True when one more deposit for `price` would put the total at risk over EMD_CAP_USD."""
    return emd_owed(exclude=exclude) + emd_for(price) > cap()


def record_acceptance(deal_id: str, price: float, now: datetime, *, label: str = "", state: str = "") -> dict[str, Any]:
    """Record an accepted price once and decide the deposit terms. Returns the stored row:
    {"emd", "deferred", "reply_line", "terms_line"}. Over the cap: deferred, and one [EMD-CAP] mail."""
    key = _key(deal_id)
    path = _path()
    with desk_state.lock(path.with_suffix(".lock")):
        data = doc()
        row = data["acceptances"].get(key)
        if row and not row.get("closed"):
            return row
        emd = emd_for(price)
        owed = emd_owed(data, exclude=key)
        deferred = owed + emd > cap()
        row = {"price": int(float(price or 0)), "emd": emd, "deferred": deferred, "at": now.isoformat(),
               "state": state, "owed_before": owed, "cap": cap(),
               "reply_line": EMD_DEFERRED if deferred else EMD_NORMAL,
               "terms_line": (f"${emd:,.0f} refundable earnest money due at the end of the 10-business-day inspection period "
                              "(or paid by the assignee)") if deferred else
                             (f"${emd:,.0f} refundable earnest money to title within 3 business days of the Effective Date")}
        data["acceptances"][key] = row
        desk_state.atomic(path, json.dumps(data, indent=1))
    if deferred:
        from engine import desk_alerts
        try:
            desk_alerts.emit("EMD-CAP", label or key,
                             f"{label or key}: an acceptance at ${row['price']:,} needs ${emd:,.0f} of earnest money, but ${owed:,.0f} is "
                             f"already owed on other accepted deals and the cap is ${cap():,.0f}.\n\nThe reply asks the agent to make the "
                             "deposit due at the end of the inspection period, or paid by the assignee. Do not wire anything until a "
                             "deposit is freed (a deal closes, is assigned, or is cancelled inside inspection).")
        except Exception:                                            # noqa: BLE001
            LOGGER.warning("EMD-CAP alert failed for %s", key)
    return row


def close(deal_id: str, outcome: str = "closed") -> None:
    key = _key(deal_id)
    with desk_state.lock(_path().with_suffix(".lock")):
        data = doc()
        if key in data["acceptances"]:
            data["acceptances"][key].update(closed=True, outcome=outcome)
            desk_state.atomic(_path(), json.dumps(data, indent=1))


# -- c. the written cancellation -----------------------------------------------------------------------------------------------------------
CANCEL_SUBJECT = "Notice of termination and earnest money refund: {label}"
CANCEL_BODY = """Hello,

Buyer gives notice that it terminates the purchase agreement for {label} (Effective Date {effective}) under its 10-business-day
inspection contingency, effective on delivery of this notice.

{title}, please return the earnest money on deposit (${amount:,.2f}) to Buyer in full. If the seller would like a mutual cancellation
and release, please send it over and I'll review it.

Thank you,
Maharsh Khatri"""


def cancellation_text(escrow: dict[str, Any]) -> tuple[str, str]:
    label = str(escrow.get("street") or f"deal {escrow['id']}")
    return (CANCEL_SUBJECT.format(label=label)[:150],
            CANCEL_BODY.format(label=label, effective=escrow.get("effective_date") or "on file",
                               title=escrow.get("title_company") or "Escrow holder", amount=float(escrow.get("amount") or 0)))


def _smtp_send(to: str, cc: list[str], subject: str, body: str, now: datetime) -> bool:
    from engine.auto_negotiator import _na
    na = _na()
    for addr in [to, *cc]:
        if na.suppression_reason(addr, now):
            return False
    account = next((a for a in na.load_accounts() if a.primary and a.user and a.password), None)
    if account is None:
        return False
    msg, mid = na.build_message(to, subject, body, cold=False, account=account)
    if cc:
        msg["Cc"] = ", ".join(cc)
    intent = na.outbox_add(message_id=mid, mailbox=account.id, recipient=to, kind="reply", now=now, subject=subject, item="cancel")
    try:
        na.send_smtp(msg, **na._kw(account))
    except Exception as exc:                                         # noqa: BLE001
        na.outbox_update(intent["intent_id"], now, status="AMBIGUOUS_PENDING" if na.classify_send_failure(exc) == "ambiguous"
                         else "CONFIRMED_FAILED", last_error=type(exc).__name__)
        return False
    na.outbox_update(intent["intent_id"], now, status="CONFIRMED_SENT", resolved_at_utc=na.utc_iso(now))
    return True


SEND = _smtp_send                                                    # tests replace it


def auto_cancel_enabled() -> bool:
    return str(os.environ.get("AUTO_CANCEL_ENABLED", "on")).strip().lower() not in {"0", "off", "false", "no"}


def send_cancellation(escrow: dict[str, Any], now: datetime) -> str:
    """Send the written cancellation + refund request to the agent (To) and the title company (Cc). -> "sent" / why not."""
    if not auto_cancel_enabled():
        return "disabled"
    agent, title = str(escrow.get("agent_email") or "").strip(), str(escrow.get("title_email") or "").strip()
    if not agent or not title:
        return "missing_agent_or_title_email"
    subject, body = cancellation_text(escrow)
    return "sent" if SEND(agent, [title], subject, body, now) else "send_failed"


# -- the desk tick: alerts and blasts outside the ledger lock -----------------------------------------------------------------------------
_blasts = None                                                        # item 2 (engine/acceptance_blast.py) plugs in here


def _load_blasts():
    try:
        import engine.acceptance_blast  # noqa: F401 - registers _blasts
    except ImportError:
        return None
    return _blasts


def _label(deal: dict[str, Any]) -> str:
    return ", ".join(str(deal.get(k)) for k in ("street", "city", "state") if deal.get(k)) or str(deal.get("id"))


def tick(now: datetime, *, dry: bool = False) -> dict[str, int]:
    """Flags no-assignment deals, decides the deposit terms of every new acceptance, and runs the acceptance buyer blasts (item 2)."""
    from engine import deal_ledger
    counts = {"double_close_flags": 0, "acceptances": 0, "emd_deferred": 0, "blasts": 0, "second_blasts": 0, "list_growth": 0}
    for key, deal in list(deal_ledger.doc()["deals"].items()):
        if deal.get("stage") in ("DEAD", "ASSIGNED_CLOSED"):
            if deal.get("accepted_at") and not dry:
                close(key, deal.get("stage", "").lower())
            continue
        updates: dict[str, Any] = {}
        if deal.get("no_assignment") and not deal.get("no_assignment_flagged"):
            if not dry and (deal.get("accepted_at") or not QUIET_UNTIL_ACCEPTED):   # v6.8 (Dec 10, Queen City): a pass never mails;
                                                                                     # the double-close warning comes with an acceptance
                flag_no_assignment(key, _label(deal), deal.get("no_assignment_words", ""))
            if deal.get("accepted_at") or not QUIET_UNTIL_ACCEPTED:
                updates["no_assignment_flagged"] = now.isoformat()
                counts["double_close_flags"] += 1
        if deal.get("accepted_at") and not deal.get("emd_decided"):
            counts["acceptances"] += 1
            row = record_acceptance(key, deal.get("accepted_price") or 0, now, label=_label(deal), state=str(deal.get("state") or "")) \
                if not dry else {"deferred": False}
            updates["emd_decided"] = "deferred" if row["deferred"] else "normal"
            if row["deferred"]:
                counts["emd_deferred"] += 1
        if deal.get("accepted_at") and not dry and _load_blasts() is not None:
            for name, value in _load_blasts()(key, deal, now).items():
                counts[name] += value
        if updates and not dry:
            with desk_state.edit(deal_ledger.path(), {"deals": {}}) as data:
                current = data["deals"].get(key)
                if current is None:
                    continue
                current.update(updates)
                if updates.get("emd_decided") == "deferred" and current.get("agent_email"):
                    deal_ledger.enqueue(current, "emd_terms", current["agent_email"], EMD_DEFERRED, "emd-cap",
                                        thread=current.get("seller_thread") or {})
    return counts


RUNNER_HOOKS = {"money_safety": tick, "money_safety_night": tick}
