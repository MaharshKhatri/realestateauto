"""v6.1 item 7: calls the operator owes.

When a counterparty asks for a call (2026-12-09: a listing agent asked for a call and it sat), one [CALL-NOW] line with a one-line script and the deal's numbers goes
into the daily digest (desk_digest, executive_digest and the sender's [AUTOPILOT-DAILY]) and stays there until the call is logged done:
`python -m engine.calls_owed --done <deal id | street>`, or a [CALL] transcript / call note on the deal after the request (engine/call_transcripts).
State: state/calls_owed.json {deal id: {asked_at, who, phone, said, done_at}} (the operator's own files: phones in full, never in a public log).
"""
from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timezone
from typing import Any

from engine import desk_state

CALL_REQUEST = re.compile(
    r"\b(?:call me|give me a (?:call|ring|buzz)|(?:can|could) you (?:give me a )?call|call me back|please call|have (?:him|her|them|your (?:partner|buyer)) call|"
    r"(?:hop|get) on a (?:quick )?(?:phone )?call|(?:talk|speak|chat) (?:on|by|over) the phone|phone call|rather talk|easier to talk|"
    r"(?:let'?s|we should|can we) (?:talk|speak|chat)(?! by (?:e-?mail|text))|call (?:my|our) (?:cell|office)|reach me at)\b", re.I)


def path():
    return desk_state.directory() / "calls_owed.json"


def doc() -> dict[str, Any]:
    return desk_state.read(path(), {"calls": {}})


def asked(text: str) -> bool:
    return bool(CALL_REQUEST.search(str(text or "")))


def note(deal: dict[str, Any], text: str, now: datetime, *, who: str = "") -> bool:
    """Record a call request on a deal (once per open request). Safe to call inside a ledger edit (its own file and lock)."""
    if not asked(text) or not deal.get("id"):
        return False
    with desk_state.edit(path(), {"calls": {}}) as data:
        row = data["calls"].get(deal["id"])
        if row and not row.get("done_at"):
            return False
        data["calls"][deal["id"]] = {"asked_at": now.isoformat(), "who": who or deal.get("agent_name") or "", "said": " ".join(str(text).split())[:160],
                                     "phone": str(deal.get("agent_phone") or ""), "street": deal.get("street") or "", "state": deal.get("state") or ""}
    return True


def _done_by_log(deal: dict[str, Any], asked_at: str) -> bool:
    return any(str(n.get("at") or "") >= asked_at for n in deal.get("call_notes") or [])


def done(ref: str, now: datetime | None = None) -> int:
    """Mark the call done by deal id or a street fragment. -> how many were closed."""
    now = now or datetime.now(timezone.utc)
    n = 0
    with desk_state.edit(path(), {"calls": {}}) as data:
        for key, row in data["calls"].items():
            if row.get("done_at"):
                continue
            if key == ref or (ref and ref.lower() in str(row.get("street") or "").lower()):
                row["done_at"] = now.isoformat()
                n += 1
    return n


def owed(now: datetime) -> list[dict[str, Any]]:
    """Open calls, oldest first, with the deal's numbers and a one-line script. A call note logged after the request closes it."""
    from engine import deal_ledger
    deals = deal_ledger.doc()["deals"]
    out, closed = [], []
    for key, row in doc()["calls"].items():
        if row.get("done_at"):
            continue
        deal = deals.get(key) or {}
        if deal.get("stage") == "DEAD" or _done_by_log(deal, row.get("asked_at") or ""):
            closed.append(key)
            continue
        out.append({"deal": key, **row, "line": line(deal, row)})
    if closed:
        with desk_state.edit(path(), {"calls": {}}) as data:
            for key in closed:
                if key in data["calls"]:
                    data["calls"][key]["done_at"] = now.isoformat()
    return sorted(out, key=lambda r: r.get("asked_at") or "")


def line(deal: dict[str, Any], row: dict[str, Any]) -> str:
    """'[CALL-NOW] 14 Example Ave (OH) Pat 5555550100: they asked for a call. Ask 90K, their number 60K, our offer 48K, ceiling 55K.
    Say: "Hi Pat, Maharsh returning your call on 14 Example Ave. ..."'"""
    from engine import deal_ledger, offer_ladder
    first = (str(row.get("who") or "").split() or ["there"])[0]
    street = row.get("street") or deal.get("street") or "the house"
    nums = []
    if ask := int(deal_ledger._amount(deal.get("ask")) or 0):
        nums.append(f"ask ${ask:,}")
    if floor := int(deal_ledger._amount((deal.get("facts") or {}).get("price_floor")) or 0):
        nums.append(f"their number ${floor:,}")
    if made := deal_ledger.offers_made(deal):
        nums.append(f"our offer ${max(made):,}")
    lad = offer_ladder.compute(deal) if deal else None
    if lad is not None and lad.ok:
        nums.append(f"ceiling ${lad.ceiling:,} (never above it)")
    script = (f'Say: "Hi {first}, it\'s Maharsh returning your call about {street}. What does the seller need to net on an as-is cash close, '
              f'and what\'s their timeline?"')
    return (f"[CALL-NOW] {street} ({row.get('state') or deal.get('state') or '?'}) {row.get('who') or 'agent'} {row.get('phone') or 'phone on the card'}: "
            f"they asked for a call on {str(row.get('asked_at') or '')[:10]}. " + ("; ".join(nums) + ". " if nums else "") + script)


def digest_lines(now: datetime) -> list[str]:
    rows = owed(now)
    if not rows:
        return []
    return [f"CALLS YOU OWE ({len(rows)}, they stay here until logged: python -m engine.calls_owed --done <street>)"] + [r["line"] for r in rows[:10]]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Calls the operator owes (v6.1 item 7)")
    ap.add_argument("--done", metavar="DEAL_OR_STREET")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args(argv)
    now = datetime.now(timezone.utc)
    if a.done:
        print(json.dumps({"closed": done(a.done, now)}))
    if a.list or not a.done:
        print("\n".join(digest_lines(now)) or "no calls owed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
