"""v5.8 item 3: proof of funds.

- An agent who asks for proof of funds is answered: it is provided with the signed purchase agreement, and the earnest money goes to the
  title company within 3 business days (AGENT_REPLY). No claim of funds, a partner or a lender we don't have.
- The deal's top 3 matched buyers (confirmed first, then the highest committed numbers, then the interested) are asked for their own proof
  of funds (`request_buyer_pofs`, queued in the deal ledger for the paced dispatcher).
- A buyer's file is stored byte-for-byte under data/pof/<buyer hash>/ (git-ignored, chmod 600) with its SHA-256 (`store`). It is never
  created or altered by software: `attachments_for` re-checks the hash and drops a file that changed.
- A buyer's POF is attached to anything only with that buyer's written consent for that deal (`record_consent`; the deal ledger reads a
  buyer's "yes, you can share my proof of funds" as consent).

    python -m engine.pof --store buyer@example.com letter.pdf
    python -m engine.pof --consent buyer@example.com DEAL_ID
    python -m engine.pof --status
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from engine import desk_state                                         # noqa: E402

from engine.outreach_policy import APPROVED_POF_LINE as AGENT_REPLY  # noqa: E402 - the one exempt sentence
BUYER_ASK = ("Quick one on this deal: could you send a proof of funds letter or a recent bank statement (account numbers blacked out)? "
             "I won't share it with anyone unless you tell me in writing that I can.")
ASKS_POF = re.compile(r"\b(?:proof of funds|pof|bank statement|funds verification|verify (?:your )?funds)\b", re.I)
CONSENT = re.compile(r"\b(?:(?:you )?(?:can|may|ok(?:ay)? to|feel free to|go ahead and) (?:share|send|forward|attach|use) (?:my|our|the|it)"
                     r"(?: (?:pof|proof of funds|letter|statement))?|(?:yes|ok(?:ay)?),? (?:share|send|forward) (?:it|my|the))\b", re.I)
NOT_CONSENT = re.compile(r"\b(?:do not|don't|dont|never|not|no)\b[^.]{0,30}\b(?:share|send|forward|attach)", re.I)
TOP_N = 3


def root() -> Path:
    return Path(os.environ.get("POF_DIR") or ROOT / "data" / "pof")


def _who(email: str) -> str:
    return hashlib.sha256(str(email).strip().casefold().encode()).hexdigest()[:20]


def _index_path() -> Path:
    return root() / "index.json"


def index() -> dict[str, Any]:
    return desk_state.read(_index_path(), {"files": {}, "consent": {}})


def store(buyer_email: str, filename: str, content: bytes, now: datetime | None = None) -> dict[str, Any]:
    """Keep the buyer's own file exactly as received. Returns its index row."""
    name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(filename).name)[:80] or "pof"
    folder = root() / _who(buyer_email)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / name
    desk_state.atomic(path, content)
    path.chmod(0o600)
    row = {"buyer": _who(buyer_email), "path": str(path.relative_to(root())), "sha256": hashlib.sha256(content).hexdigest(),
           "stored_at": (now or datetime.now(timezone.utc)).isoformat()}
    with desk_state.edit(_index_path(), {"files": {}, "consent": {}}) as data:
        data["files"].setdefault(row["buyer"], []).append(row)
    return row


def record_consent(buyer_email: str, deal_id: str, evidence: str, now: datetime | None = None) -> None:
    with desk_state.edit(_index_path(), {"files": {}, "consent": {}}) as data:
        data["consent"].setdefault(_who(buyer_email), {})[str(deal_id)] = {
            "evidence": str(evidence)[:120], "at": (now or datetime.now(timezone.utc)).isoformat()}


def gives_consent(text: str) -> bool:
    text = str(text or "")
    return bool(CONSENT.search(text)) and not NOT_CONSENT.search(text)


def attachments_for(buyer_email: str, deal_id: str) -> list[Path]:
    """The buyer's stored POF files, only with their written consent for this deal, and only while unchanged."""
    data = index()
    who = _who(buyer_email)
    if str(deal_id) not in data["consent"].get(who, {}):
        return []
    out = []
    for row in data["files"].get(who, []):
        path = root() / row["path"]
        if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == row["sha256"]:
            out.append(path)
    return out


def top_buyers(deal: dict[str, Any], n: int = TOP_N) -> list[str]:
    from engine import deal_ledger
    rows = [(who, b) for who, b in (deal.get("buyers") or {}).items()
            if "@" in who and not b.get("withdrawn") and (b.get("anti_circumvention_confirmed") or b.get("interested") or b.get("qualified"))]
    rows.sort(key=lambda r: (not r[1].get("anti_circumvention_confirmed"), -deal_ledger._amount(r[1].get("committed_price")),
                             not r[1].get("interested"), r[0]))
    return [who for who, _b in rows[:n]]


def request_buyer_pofs(deal: dict[str, Any], trigger: str) -> list[str]:
    """Queue the POF ask to the deal's top 3 matched buyers (mutates `deal` inside a ledger edit). Buyers who already sent a file are skipped."""
    from engine import deal_ledger
    have = set(index()["files"])
    asked = []
    for who in top_buyers(deal):
        if _who(who) in have:
            continue
        b = deal["buyers"][who]
        if deal_ledger.enqueue(deal, "pof_request", who, BUYER_ASK, "pof:" + trigger, thread=b.get("thread") or {}):
            asked.append(who)
    return asked


LENDER_ASK = ("Hi, I have a property where the listing agent is asking for proof of funds before the seller signs. Could you send a "
              "proof-of-funds or pre-approval letter for a cash purchase on this deal? Thank you, Maharsh Khatri")


def lender_email() -> str:
    """The operator's transactional lender for POF letters (POF_LENDER_EMAIL in .env); "" = the operator asks by hand."""
    return str(os.environ.get("POF_LENDER_EMAIL") or "").strip().lower()


def on_agent_request(deal: dict[str, Any], trigger: str, text: str = "") -> dict[str, Any]:
    """v6.0 item 16: an agent asked for proof of funds. Mutates `deal` (call inside a ledger edit): the top 3 buyers are asked for theirs,
    a lender letter is requested (queued to POF_LENDER_EMAIL when set, else flagged for the operator) and one [POF-REQUEST] alert goes
    out. The reply engine answers only with APPROVED_POF_LINE (no claim of a letter we don't have). -> what was done."""
    from engine import deal_ledger, desk_alerts
    asked = request_buyer_pofs(deal, trigger)
    lender = lender_email()
    lender_queued = bool(lender and deal_ledger.enqueue(deal, "lender_letter_request", lender, LENDER_ASK, "pof-lender:" + trigger))
    deal["pof_lender_requested"] = "queued" if lender_queued else "operator"
    have = [who for who in top_buyers(deal) if attachments_for(who, str(deal.get("id") or ""))]
    label = ", ".join(str(deal.get(k)) for k in ("street", "city", "state") if deal.get(k)) or str(deal.get("id") or "deal")
    body = (f"{label}: the agent asked for proof of funds.\n\nTheir words:\n{str(text or '')[:500]}\n\n"
            f"Our answer: {agent_answer(deal)}\n\n"
            f"Buyers asked for their own POF: {len(asked)} ({', '.join(asked) or 'none matched yet'}).\n"
            f"Buyer POFs on file with consent for this deal: {len(have)}.\n"
            + (f"Lender letter request queued to {lender}.\n" if lender_queued else
               "Lender letter: no POF_LENDER_EMAIL is set: ask your transactional lender for a letter by hand.\n")
            + "Nothing claims a letter we don't have; a buyer's POF is attached only with that buyer's written consent.")
    try:
        desk_alerts.emit("POF-REQUEST", f"{label}: proof of funds requested", body)
    except Exception:                                                # noqa: BLE001
        pass
    return {"buyers_asked": asked, "lender": deal["pof_lender_requested"], "on_file": len(have)}


# v7.3 (operator 2026-12-12): a deal whose agent already received a CONDITIONAL lender approval for the purchase (a transactional lender's
# letter, not cash on deposit) gets that described truthfully instead of "provided with the signed purchase agreement". It never says the
# money is in the bank, never names the lender as ours ("my lender" stays refused by the claim guards) and never claims a new letter.
CONDITIONAL_LINE = ("The funding approval I sent over is a conditional approval from a transactional lender for this purchase, not cash on "
                    "deposit, and the earnest money goes to the title company within 3 business days.")
APPROVAL_KINDS = ("conditional_lender_approval",)


def funding_approval(deal: dict[str, Any] | None) -> dict[str, Any]:
    """The funding approval on record for this deal (deal facts "funding_approval"), {} when none or of an unknown kind."""
    fa = ((deal or {}).get("facts") or {}).get("funding_approval") or {}
    return fa if isinstance(fa, dict) and fa.get("kind") in APPROVAL_KINDS and fa.get("sent_on") else {}


def agent_answer(deal: dict[str, Any] | None) -> str:
    """The one proof-of-funds sentence for this deal's agent."""
    return CONDITIONAL_LINE if funding_approval(deal) else AGENT_REPLY


def answer_for(street: str, state: str) -> str:
    """agent_answer() for the deal at this street (the plain approved line when the ledger can't be read or has no such deal)."""
    try:
        from engine import deal_ledger
        return agent_answer(deal_ledger.doc()["deals"].get(deal_ledger.identifier(street, state)))
    except Exception:                                                # noqa: BLE001 - the plain line is always true
        return AGENT_REPLY


def record_funding_approval(deal_id: str, sent_on: str, kind: str = "conditional_lender_approval") -> dict[str, Any]:
    """Operator: the agent already received a funding approval for this deal (sent by hand). Stores kind + date only (no lender, amount
    or file), so the reply engine describes it exactly as what it is."""
    from engine import deal_ledger, desk_state
    if kind not in APPROVAL_KINDS:
        raise ValueError(f"unknown kind {kind!r}; known: {', '.join(APPROVAL_KINDS)}")
    datetime.fromisoformat(sent_on)
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as data:
        deal = data["deals"].get(deal_id)
        if deal is None:
            raise KeyError(f"no deal {deal_id!r} in the ledger")
        deal.setdefault("facts", {})["funding_approval"] = {"kind": kind, "sent_on": sent_on}
        return deal["facts"]["funding_approval"]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Buyer proof-of-funds files (stored as received; shared only with consent)")
    ap.add_argument("--store", nargs=2, metavar=("EMAIL", "FILE"))
    ap.add_argument("--consent", nargs=2, metavar=("EMAIL", "DEAL"))
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--funding-approval", nargs=2, metavar=("DEAL_ID", "SENT_ON"),
                    help="the agent already has a conditional lender approval for this deal (date sent, YYYY-MM-DD)")
    a = ap.parse_args(argv)
    if a.funding_approval:
        print(json.dumps(record_funding_approval(*a.funding_approval)))
    if a.store:
        print(json.dumps(store(a.store[0], a.store[1], Path(a.store[1]).read_bytes()), indent=1))
    if a.consent:
        record_consent(a.consent[0], a.consent[1], "operator: written consent on file")
    if a.status:
        data = index()
        print(json.dumps({"buyers_with_files": len(data["files"]), "consents": sum(len(v) for v in data["consent"].values())}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
