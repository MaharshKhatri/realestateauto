"""v7.1 reverse wholesaling, part 2: an ongoing relationship with every cash buyer, not one note and done.

    tier        A  closed a deal with us, or a locked buy box + proof of funds / 3+ recorded buys + a reply in the last 60 days
                B  a locked buy box, or a reply in the last 90 days
                C  evidence they buy (recorded deeds, a stated box, a research pack) but no reply yet
                D  dormant: passed on everything, stopped, no reachable e-mail, or 3 unanswered check-ins in a row (90-day rest)
    cadence     A every 7 days, B 14, C 21, D 90 (only after the rest, and never for a stop)
    message     price-free and property-free, always: the next missing buy-box question while the box is incomplete; "still the same
                box?" when a locked box is older than 45 days; otherwise "what are you buying right now in <metro>?". Michigan and Alabama
                buyers never see a price in it (buy-box only). No street, ZIP-of-a-house, agent or listing detail ever.
    dispatch    dispatch_one() runs inside the sender's priority tick (tick_priority_desk), one check-in a cycle at most, through the same
                gates as a buyer pitch: the global stop list, the deliverability shield, live DNS, the verifier, the state gate (buyer
                marketing, Indiana's sentence + legal name), copy checks + the CAN-SPAM postal and opt-out line, conversation.may_send
                (kind "buyer_checkin": the person's whole history, cold cap 3 for anyone who never replied), the mailbox caps / gap /
                health, the outbox (PENDING before SMTP, ambiguous never retried) and dispatch_guard.

Nothing here raises a cap or a gap. State: desk_state.directory()/buyer_relationships.json (env WHOLESALE_BUYER_RELATIONSHIPS).

CLI:  python -m engine.buyer_relationships --due [--json]      who is due now, with tier and the drafted text (sends nothing)
      python -m engine.buyer_relationships --tiers [--json]    tier counts by metro
      python -m engine.buyer_relationships --closed EMAIL      record a closed deal with this buyer (moves them to tier A)
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from engine import buy_box, desk_state

LOGGER = logging.getLogger(__name__)

ENABLED = True                       # conftest turns it off for older fixtures
CADENCE_DAYS = {"A": 7, "B": 14, "C": 21, "D": 90}
TIER_ORDER = {"A": 0, "B": 1, "C": 2, "D": 3}
MAX_UNANSWERED = 3                   # unanswered check-ins in a row before a 90-day rest
REST_DAYS = 90
A_REPLY_DAYS = 60
B_REPLY_DAYS = 90
PER_CYCLE = 1                        # check-ins per sender cycle (the rest wait for the next one)
DAILY_MAX = 40                       # check-ins a day across the fleet (inside every mailbox's own cold cap)
BUY_BOX_ONLY_STATES = frozenset({"MI", "AL"})
NO_BUYER_MARKETING = frozenset({"PA"})


def path() -> Path:
    env = os.environ.get("WHOLESALE_BUYER_RELATIONSHIPS")
    return Path(env) if env else desk_state.directory() / "buyer_relationships.json"


def load() -> dict[str, Any]:
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and isinstance(data.get("buyers"), dict) else {"buyers": {}}
    except (OSError, ValueError):
        return {"buyers": {}}


def _iso(now: datetime) -> str:
    return now.astimezone(UTC).isoformat(timespec="seconds")


def _when(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def buyer_key(row: dict[str, Any]) -> str:
    email = str(row.get("email") or "").strip().lower()
    return email if "@" in email else ""


def registry() -> list[dict[str, Any]]:
    try:
        from engine import anthropic_dispo_brain
        return list(anthropic_dispo_brain.registry())
    except Exception:                                                # noqa: BLE001 - unreadable registry = nobody due
        return []


def _person(email: str) -> Any:
    try:
        from engine import conversation
        return conversation.person_state(email)
    except Exception:                                                # noqa: BLE001
        return None


def last_reply_at(email: str, row: dict[str, Any]) -> datetime | None:
    """The newest reply we know of: the conversation memory (every mailbox, every channel) or the registry's replied_at."""
    best = _when(row.get("replied_at"))
    ps = _person(email)
    if ps is not None:
        try:
            last_in = ps.last_in
            if last_in and last_in.get("_ts"):
                best = max(filter(None, [best, last_in["_ts"]]))
        except Exception:                                            # noqa: BLE001
            pass
    return best


def _metro(row: dict[str, Any], box: dict[str, Any]) -> str:
    metros = box.get("metros") or []
    return str(row.get("market") or (metros[0] if metros else "") or "").split(",")[0].strip()


def _state(row: dict[str, Any], box: dict[str, Any]) -> str:
    st = str(row.get("state") or box.get("state") or "").strip().upper()
    if not st:
        market = str(row.get("market") or "")
        if "," in market:
            st = market.rsplit(",", 1)[1].strip().upper()[:2]
    return st


def stopped(row: dict[str, Any]) -> bool:
    if row.get("opted_out") or row.get("do_not_contact") or row.get("do_not_cold_email") or row.get("bounced"):
        return True
    if str(row.get("email_verdict") or "").upper().startswith("INVALID"):
        return True
    return str(row.get("disposition") or "").lower() in {"pass", "passed", "stop", "dead"}


def tier(row: dict[str, Any], box: dict[str, Any], rel: dict[str, Any], now: datetime) -> tuple[str, list[str]]:
    """(tier, reasons): a pure function of the registry row, the stored buy box and our relationship record."""
    email = buyer_key(row)
    if not email or stopped(row):
        return "D", ["no reachable e-mail or a stop / pass on record"]
    unanswered = int(rel.get("unanswered") or 0)
    if unanswered >= MAX_UNANSWERED:
        return "D", [f"{unanswered} check-ins unanswered in a row: resting {REST_DAYS} days"]
    replied = _when(rel.get("replied_at")) or _when(row.get("replied_at"))
    reasons: list[str] = []
    closed = int(rel.get("closed") or 0) + int(row.get("closed_with_us") or 0)
    is_locked = buy_box.locked(box, now)
    proof = box.get("pof") == "on_file" or bool(row.get("pof_on_file")) or int(row.get("purchases") or 0) >= 3
    if closed:
        return "A", [f"closed {closed} deal(s) with us"]
    if is_locked and proof and replied and now - replied <= timedelta(days=A_REPLY_DAYS):
        return "A", ["locked buy box", "proof of funds or 3+ recorded buys", "replied in the last 60 days"]
    if is_locked:
        reasons.append("locked buy box")
    if replied and now - replied <= timedelta(days=B_REPLY_DAYS):
        reasons.append("replied in the last 90 days")
    if reasons:
        return "B", reasons
    return "C", ["buys (records / research) but no reply yet"]


def message(row: dict[str, Any], box: dict[str, Any], now: datetime, *, live_metros: set[str] | None = None) -> tuple[str, str, str]:
    """(kind, subject, body) of the next check-in: price-free and property-free. kind: question / reconfirm / buying_now."""
    from engine import buyer_shortlist
    metro = _metro(row, box) or "your area"
    st = _state(row, box)
    hi = buyer_shortlist._hi(row.get("name"))
    question = buy_box.next_question(box)
    if question:
        return ("question", f"Your buy box in {metro}",
                f"{hi}\n\nI line up as-is houses for cash buyers in {metro} and want to send you only what fits. {question}")
    shown = buy_box.summary(box, prices=st not in BUY_BOX_ONLY_STATES)
    if buy_box.stale(box, now):
        return ("reconfirm", f"Still buying in {metro}?",
                f"{hi}\n\nLast time you told me your box was: {shown}. Is that still right, or has anything changed on areas, "
                f"price or rehab level?")
    working = live_metros is not None and metro.lower() in {m.lower() for m in live_metros}
    lead = f"I'm working on a few as-is houses in {metro} right now. " if working else ""
    return ("buying_now", f"What are you buying in {metro} this month?",
            f"{hi}\n\n{lead}What are you buying right now? I have your box as: {shown}. Same box, or has anything shifted?")


def due(row: dict[str, Any], box: dict[str, Any], rel: dict[str, Any], now: datetime) -> tuple[bool, str, list[str]]:
    t, reasons = tier(row, box, rel, now)
    if t == "D" and (not buyer_key(row) or stopped(row)):
        return False, t, reasons
    last = _when(rel.get("last_out"))
    if t == "D":                                                     # resting after 3 unanswered: one try after the rest, then quiet
        if last and now - last < timedelta(days=REST_DAYS):
            return False, t, reasons
    elif last and now - last < timedelta(days=CADENCE_DAYS[t]):
        return False, t, reasons
    st = _state(row, box)
    if st in NO_BUYER_MARKETING:
        return False, t, reasons + [f"{st}: no buyer marketing"]
    return True, t, reasons


def live_metros() -> set[str]:
    try:
        from engine import buyer_targets
        return {str(m.get("metro") or "") for m in buyer_targets.metros(datetime.now(UTC)) if m.get("deals")}
    except Exception:                                                # noqa: BLE001
        return set()


def due_list(now: datetime, *, rows: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Every buyer due a check-in now, best tier first, then most overdue."""
    if not ENABLED:
        return []
    rels = load()["buyers"]
    boxes = buy_box.load()
    metros = live_metros()
    out = []
    for row in rows if rows is not None else registry():
        email = buyer_key(row)
        if not email:
            continue
        rel = dict(rels.get(email) or {})
        if (reply := last_reply_at(email, row)) and (not _when(rel.get("replied_at")) or reply > _when(rel["replied_at"])):
            rel["replied_at"] = _iso(reply)
            if (last := _when(rel.get("last_out"))) and reply > last:
                rel["unanswered"] = 0
        box = boxes.get(email) or buy_box.seed_fields(row)[0]
        ok, t, reasons = due(row, box, rel, now)
        if not ok:
            continue
        kind, subject, body = message(row, box, now, live_metros=metros)
        last = _when(rel.get("last_out"))
        out.append({"email": email, "tier": t, "reasons": reasons, "kind": kind, "subject": subject, "body": body,
                    "state": _state(row, box), "metro": _metro(row, box), "verdict": row.get("email_verdict") or "",
                    "overdue_days": round(((now - last).total_seconds() / 86400) if last else 999.0, 1)})
    out.sort(key=lambda r: (TIER_ORDER[r["tier"]], -r["overdue_days"]))
    return out


def has_due(now: datetime) -> bool:
    try:
        return ENABLED and not daily_full(now) and bool(due_list(now))
    except Exception:                                                # noqa: BLE001
        return False


def daily_full(now: datetime) -> bool:
    day = now.astimezone(UTC).date().isoformat()
    return sum(1 for r in load()["buyers"].values() if str(r.get("last_out") or "").startswith(day)) >= DAILY_MAX


def record_out(email: str, kind: str, now: datetime, message_id: str, mailbox: str) -> None:
    with desk_state.edit(path(), {"buyers": {}}) as doc:
        rel = doc.setdefault("buyers", {}).setdefault(email, {})
        last = _when(rel.get("last_out"))
        replied = _when(rel.get("replied_at"))
        prior = 0 if (replied and (not last or replied > last)) else int(rel.get("unanswered") or 0)
        rel["unanswered"] = prior + 1                                # check-ins sent since their last reply
        rel.update(last_out=_iso(now), last_kind=kind, last_message_id=message_id, last_mailbox=mailbox,
                   touches=int(rel.get("touches") or 0) + 1)


def record_reply(email: str, now: datetime) -> None:
    email = email.strip().lower()
    with desk_state.edit(path(), {"buyers": {}}) as doc:
        rel = doc.setdefault("buyers", {}).setdefault(email, {})
        rel.update(replied_at=_iso(now), unanswered=0)


def record_closed(email: str, now: datetime) -> None:
    email = email.strip().lower()
    with desk_state.edit(path(), {"buyers": {}}) as doc:
        rel = doc.setdefault("buyers", {}).setdefault(email, {})
        rel.update(closed=int(rel.get("closed") or 0) + 1, closed_at=_iso(now), unanswered=0)


def compose(item: dict[str, Any]) -> tuple[str, str]:
    """The final subject and body: the state's statutory lines (Indiana) and the CAN-SPAM postal + opt-out line."""
    from engine import send_state_gate
    import scripts.national_autopilot as na  # noqa: PLC0415 - the sender's own helpers
    body = item["body"]
    if lines := send_state_gate.disclosure_lines(item.get("state")):
        body += "\n\n" + "\n".join(lines)
    op = na.hc.operator()
    body += "\n\n" + str(op.get("name") or "Maharsh Khatri") + ", " + str(op.get("postal") or "") + "\n" + na.hc.OPT_OUT_LINE
    return item["subject"], body


def send_problem(item: dict[str, Any], subject: str, body: str) -> str:
    """Copy / state checks every check-in passes ('' = fine). Never a street, never property marketing."""
    from engine import outreach_policy, send_state_gate
    if why := outreach_policy.cold_error(subject, body):
        return "copy: " + why
    if send_state_gate.names_a_property(item["body"]) or outreach_policy.GENERIC_ADDRESS.search(item["body"]):
        return "names_a_property"
    if why := send_state_gate.blocked_reason(item.get("state") or "", send_state_gate.BUYER_MARKETING, body):
        return why
    return ""


# v8.2.17 (2026-12-19 audit: dispatch_one had no listing-agent, operator-only or held-pitch check of its own): every check-in passes the same
# eligibility a buyer pitch does before an outbox row is written. `BUYER_CHECKINS=off` stops them entirely.
CHECKINS_ON = os.environ.get("BUYER_CHECKINS", "on").strip().lower() not in ("0", "off", "false", "no")
FULL_ELIGIBILITY = True


def held_contacts() -> set[str]:
    """Addresses with a buyer action the operator holds on any live deal (status held / held_ops / human_required): a hold means hands off."""
    try:
        from engine import deal_ledger                                       # noqa: PLC0415
        deals = deal_ledger.doc()["deals"]
    except Exception:                                                        # noqa: BLE001 - an unreadable ledger holds every check-in
        return {"*"}
    out: set[str] = set()
    for d in deals.values():
        for a in (d.get("actions") or {}).values():
            if str(a.get("status") or "").startswith("held") or a.get("status") == "human_required":
                if a.get("to"):
                    out.add(str(a["to"]).lower())
    return out


def checkin_block(dest: str, now: datetime, held: set[str] | None = None) -> str:
    """Why this buyer gets no check-in ('' = may go): listing agent, operator-only / hand-handled / stop list, a held pitch."""
    if not FULL_ELIGIBILITY:
        return ""
    from engine import listing_agents, send_lockdown                          # noqa: PLC0415
    try:
        if listing_agents.is_listing_agent(dest):
            return "listing_agent"
    except Exception:                                                        # noqa: BLE001
        return "listing_agent_unknown"
    try:
        if why := send_lockdown.email_block([dest], primary=False):
            return "lockdown: " + why[:60]
    except Exception:                                                        # noqa: BLE001 - an unreadable stop / operator-only list fails closed
        return "lockdown_unreadable"
    held = held_contacts() if held is None else held
    if "*" in held or dest.lower() in held:
        return "held_pitch"
    return ""


def dispatch_one(now: datetime, accounts: list[Any], state: dict[str, Any], used: dict[str, int], caps: dict[str, int]) -> dict[str, Any] | None:
    """Send the best due check-in from one healthy mailbox under its cap (None = nothing went). Called by tick_priority_desk."""
    if not ENABLED or not CHECKINS_ON or not accounts or daily_full(now):
        return None
    from engine import conversation, desk_dispatch, mailbox_pool
    na = desk_dispatch._na()
    held = held_contacts() if FULL_ELIGIBILITY else set()
    tried = 0
    for item in due_list(now):
        if tried >= 12:
            break
        tried += 1
        dest = item["email"]
        if why := checkin_block(dest, now, held):
            LOGGER.info("check-in skipped: %s", why.split(":")[0])
            continue
        if why := desk_dispatch.cold_send_block(dest, state, now, stored_verdict=item["verdict"]):
            LOGGER.info("check-in skipped: %s", why.split(":")[0])
            continue
        subject, body = compose(item)
        if send_problem(item, subject, body):
            continue
        owner = conversation.owner_mailbox(dest)
        pool = [a for a in accounts if a.id == owner] if owner and any(a.id == owner for a in accounts) else \
            sorted((a for a in accounts if a.id != "primary"), key=lambda a: used.get(a.id, 0) / max(1, caps.get(a.id, 1)))
        account = next((a for a in pool if used.get(a.id, 0) < caps.get(a.id, 0) and mailbox_pool.ready(a, state, now)
                        and mailbox_pool.domain_room(a.user, dest, state.get("sends", []), now)
                        and not na.daily_cap_block(a, state, now)), None)
        if account is None:
            continue
        if conversation.refused(conversation.may_send(dest, "email", "buyer_checkin", body, "", now, mailbox=account.id,
                                                      healthy_mailboxes=[a.id for a in accounts])):
            continue
        if na.suppression_reason(dest, now) or na.is_suppressed(state, dest):
            continue
        msg, mid = na.build_message(dest, subject, body, cold=True, in_reply_to=None, references=None, account=account)
        rec = {"message_id": mid, "item": f"checkin:{dest}", "account": account.id, "to": dest, "subject": subject, "street": "",
               "state": item.get("state") or "", "timestamp": na.utc_iso(now), "status": "sending",
               "sender_domain": account.user.rpartition("@")[2], "kind": "dispo", "track": "partner", "dispo_kind": "buyer_checkin"}
        try:
            intent = na.outbox_add(message_id=mid, mailbox=account.id, recipient=dest, kind="dispo", now=now, subject=subject,
                                   item=rec["item"])
        except na.DispatchBlocked:
            continue
        state.setdefault("sends", []).append(rec)
        na.save_state(state)
        try:
            with na.dispatch_guard(dest, now):
                na.send_smtp(msg, **na._kw(account))
        except Exception as exc:                                     # noqa: BLE001
            uncertain = na.classify_send_failure(exc) == "ambiguous"
            rec["status"] = "ambiguous" if uncertain else "failed"
            na.outbox_update(intent["intent_id"], now, status="AMBIGUOUS_PENDING" if uncertain else "CONFIRMED_FAILED",
                             last_error=type(exc).__name__)
            na.save_state(state)
            return {"action": rec["status"], "account": account.id, "kind": "buyer_checkin"}
        rec["status"] = "sent"
        na._pace(state, account.id, now, None)
        na.save_state(state)
        na.outbox_update(intent["intent_id"], now, status="CONFIRMED_SENT", resolved_at_utc=na.utc_iso(now))
        conversation.outbound_email(dest, body, kind="buyer_checkin", mailbox=account.id, message_id=mid, now=now)
        record_out(dest, item["kind"], now, mid, account.id)
        return {"action": "sent", "kind": "buyer_checkin", "tier": item["tier"], "account": account.id, "message_id": mid}
    return None


def tier_counts(now: datetime) -> dict[str, dict[str, int]]:
    rels = load()["buyers"]
    boxes = buy_box.load()
    out: dict[str, dict[str, int]] = {}
    for row in registry():
        email = buyer_key(row)
        box = boxes.get(email) or buy_box.seed_fields(row)[0]
        t, _ = tier(row, box, rels.get(email) or {}, now)
        metro = _metro(row, box) or "?"
        out.setdefault(metro, {"A": 0, "B": 0, "C": 0, "D": 0})[t] += 1
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--due", action="store_true")
    ap.add_argument("--tiers", action="store_true")
    ap.add_argument("--closed")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--limit", type=int, default=20)
    args = ap.parse_args(argv)
    now = datetime.now(UTC)
    if args.closed:
        record_closed(args.closed, now)
        print(f"recorded a closed deal: tier A from now on ({args.closed.split('@')[-1]})")
    if args.due:
        rows = due_list(now)[: args.limit]
        if args.json:
            print(json.dumps([{k: v for k, v in r.items() if k != "email"} | {"domain": r["email"].split("@")[-1]} for r in rows], indent=1))
        else:
            for r in rows:
                print(f"[{r['tier']}] {r['metro'] or '?':<16} {r['kind']:<11} {r['email'].split('@')[-1]:<28} {r['subject']}")
            print(f"{len(rows)} due (showing up to {args.limit})")
    if args.tiers:
        counts = tier_counts(now)
        print(json.dumps(counts, indent=1, sort_keys=True) if args.json else
              "\n".join(f"{m:<20} A {c['A']:>3}  B {c['B']:>3}  C {c['C']:>3}  D {c['D']:>3}" for m, c in sorted(counts.items())))
    if not (args.due or args.tiers or args.closed):
        ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
