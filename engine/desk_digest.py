"""The hourly "[DESK-DIGEST]" to the operator (v5.7 item 4).

Every inbound since the last digest, from all 11 mailboxes, the SMS desk and Google Voice, grouped by deal: what they said last, what the
system answered (texts and e-mails we sent since), and the next step. Every inbound on any channel is applied to its deal once
(deal_ledger.apply_message records the message id and time in `observed` and the words in `last_said`), so the deal ledger is the one
source; SMS bodies come from sms_history (both directions). Nothing is mailed when nothing came in. The run log gets counts only.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

EVERY = timedelta(minutes=60)
FIRST_LOOKBACK = timedelta(hours=1)


def _state_path() -> Path:
    from engine import desk_state
    return Path(desk_state.directory()) / "desk_digest.json"


def _parse(value: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _sms_rows(since: datetime) -> dict[str, list[tuple[datetime, str, str]]]:
    from engine import deal_ledger, sms_transport
    p = Path(sms_transport.root()) / "sms_compliance.db"
    out: dict[str, list[tuple[datetime, str, str]]] = {}
    if not p.exists():
        return out
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(sms_history)")}
        if not cols:                                                   # v6.2: a compliance db with no history table yet is an empty day
            return out
        direction = "direction" if "direction" in cols else "'out'"
        for phone, body, at, d in con.execute(f"SELECT phone, body, at, {direction} FROM sms_history WHERE at>=?", (since.isoformat(),)):
            when = _parse(at)
            if when:
                out.setdefault(deal_ledger.digits(phone)[-10:], []).append((when, d, body or ""))
    finally:
        con.close()
    return out


def _next_step(deal: dict[str, Any]) -> str:
    from engine import walkthroughs
    row = walkthroughs.get(deal.get("id", "")) if deal.get("id") else None
    if row and row["status"] not in {"done", "video"}:
        return f"walkthrough {row['status']} for {row['slot'][:16]}" + (f" (walker {row['walker_name']})" if row.get("walker") else "")
    # v7.3 (Dec 12: a Columbus deal, UNDER_CONTRACT at $95K, printed "polite pass sent; 21-day check-in" from an old pass flag): a signed or
    # accepted deal is described by its contract, whatever older flags it still carries
    from engine import dispo_ladder
    if dispo_ladder.under_contract(deal):
        price = dispo_ladder.contract_price(deal)
        return ("under contract" + (f" at ${price:,}" if price else "") + ": lock a buyer's written commitment before the inspection deadline; "
                "title / assignment")
    if deal.get("seller_net_alert_pending") or deal.get("competing_offer_at"):
        return "call the agent ([CALL-NOW] sent)"
    if deal.get("polite_pass_sent_at") and deal.get("stage") not in ("BUYER_MATCHED", "WALKTHROUGH_OPEN"):
        return "polite pass sent; 21-day check-in"
    stage = deal.get("stage") or "INQUIRY"
    return {"INQUIRY": "get the condition and the seller's net", "CONDITION_KNOWN": "get the seller's net",
            "FLOOR_CONFIRMED": "price against the confirmed buyer number", "WALKTHROUGH_OPEN": "fill the walkthrough",
            "BUYER_MATCHED": "lock the buyer's number", "UNDER_CONTRACT": "buyer commitment / title",
            "DEAD": "nothing (closed)"}.get(stage, stage.lower())


def build(now: datetime, since: datetime) -> tuple[str, dict[str, int]]:
    """-> (mail body, counts). Groups every deal with an inbound after `since`."""
    from engine import deal_ledger
    deals = deal_ledger.doc()["deals"]
    sms = _sms_rows(since)
    blocks, counts = [], {"deals": 0, "inbound": 0, "sms_in": 0, "answered": 0}
    for deal in sorted(deals.values(), key=lambda d: d.get("last_seller_at") or "", reverse=True):
        seen = [t for t in ((deal.get("observed") or {}).values()) if (w := _parse(t)) and w >= since]
        phone = deal_ledger.digits(deal.get("agent_phone"))[-10:]
        texts = sms.get(phone, []) if phone else []
        if not seen and not any(d == "in" for _w, d, _b in texts):
            continue
        counts["deals"] += 1
        counts["inbound"] += len(seen)
        counts["sms_in"] += sum(d == "in" for _w, d, _b in texts)
        lines = [f"{deal.get('street')}, {deal.get('city') or ''} {deal.get('state') or ''} ({deal.get('agent_name') or 'agent'}, "
                 f"stage {deal.get('stage')}): {len(seen)} new message(s)"]
        if deal.get("last_said"):
            lines.append(f"  They said: {deal['last_said']}")
        for when, d, body in sorted(texts)[-4:]:
            lines.append(f"  {'Text in ' if d == 'in' else 'We texted'} {when:%H:%M}Z: {' '.join(body.split())[:200]}")
        sent = [a for a in (deal.get("actions") or {}).values() if a.get("status") in {"sent", "held", "pending"} and (_parse(a.get("updated")) or since - timedelta(1)) >= since]
        for a in sent[:3]:
            verb = "We e-mailed" if a.get("status") == "sent" else "Waiting to e-mail"
            lines.append(f"  {verb} ({a.get('kind')}): {' '.join(str(a.get('body') or '').split())[:200]}")
        counts["answered"] += any(a.get("status") == "sent" for a in sent) or any(d == "out" for _w, d, _b in texts)
        lines.append(f"  Next: {_next_step(deal)}")
        blocks.append("\n".join(lines))
    head = (f"Every inbound since {since.astimezone(timezone.utc):%H:%M} UTC, by deal ({counts['deals']} deals, "
            f"{counts['inbound']} messages on any channel, {counts['sms_in']} texts).\n")
    return head + "\n\n".join(blocks) + "\n", counts


def run(now: datetime, *, dry: bool = False) -> dict[str, int]:
    from engine import desk_alerts, desk_state
    st = desk_state.read(_state_path(), {})
    last = _parse(st.get("last")) or now - FIRST_LOOKBACK
    if now - last < EVERY - timedelta(minutes=2):
        return {"desk_digest": 0}
    body, counts = build(now, last)
    if counts["deals"] and not dry:
        from engine import digest_header                                # v6.1: buyers / mailboxes / texts / calls owed on top
        desk_alerts.emit("DESK-DIGEST", f"{now.astimezone(timezone.utc):%Y-%m-%d %H:00}Z", digest_header.prepend(body, now))
    if not dry:
        desk_state.atomic(_state_path(), json.dumps({"last": now.astimezone(timezone.utc).isoformat()}))
    return {"desk_digest": int(bool(counts["deals"])), **counts}


RUNNER_HOOKS = {"desk_digest": run, "desk_digest_night": run}
