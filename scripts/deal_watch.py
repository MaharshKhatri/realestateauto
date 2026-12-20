"""Read-only weekend watch (v8.2.14): services, approval backlog, unanswered inbound, stop lists, operator-only locks and watched deals.

Operator directive 2026-12-18: "Weekend monitoring through Wednesday, event-driven ... No paid model APIs or additional subscriptions ...
Monitoring is read-only. No automatic contractual decisions."

It reads only. It never sends to a counterparty, never edits the queue, a deal, a stop list or an approval, and calls no model. When
something new needs the operator it e-mails ONE "[DEAL-WATCH]" alert to the operator's own alert inbox (engine.desk_alerts), with
counts, ids and the last 4 digits of a phone, never a message body. The same problem is repeated at most every REPEAT_HOURS.

Config (on the VM, never in the repository): state/watch_deals.json
    {"until": "2026-12-24T00:00:00-05:00",
     "services": ["wholesale-autopilot.service", "autonomous-sms.service"],
     "timers": ["wholesale-watchdog.timer"],
     "operator_only": ["<10-digit phone>", ...],
     "deals": [{"match": "<street words>", "key": "<optional deal key>", "label": "<short label>", "deadline": "<ISO>", "deadline_name": "Section 3 notice",
                "verified_copy_only": true, "contract": true}]}
    A configured "key" is checked (live, not a title record, street holds the match words, signed when "contract"); a wrong key is reported,
    never replaced by a guess. Buyers are reported as confirmations vs committed prices vs committed with proof of funds.

    python scripts/deal_watch.py --check [--dry-run] [--json]
Exit 0 always (a watch that crashes is a watch nobody reads): a check that fails is itself reported as a problem.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from engine import desk_state  # noqa: E402

REPEAT_HOURS = 6.0
UNANSWERED_STALE_MINUTES = 40          # the unanswered scan runs every 10 minutes in watch hours
INBOUND_OVERDUE_MINUTES = 45
DEADLINE_WARN_HOURS = (72, 48, 24, 6)


def config_path() -> Path:
    return desk_state.directory() / "watch_deals.json"


def status_path() -> Path:
    return desk_state.directory() / "deal_watch_status.json"


def memo_path() -> Path:
    return desk_state.directory() / "deal_watch_state.json"


def last4(phone: Any) -> str:
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    return "..." + digits[-4:] if digits else "?"


def _when(value: Any) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


# -- checks: each returns a list of (code, detail) problems and fills `facts` -------------------------------------------------------------

def check_services(cfg: dict, facts: dict, run=subprocess.run) -> list[tuple[str, str]]:
    out = []
    units = list(cfg.get("services") or ["wholesale-autopilot.service", "autonomous-sms.service"]) + list(cfg.get("timers") or [])
    facts["services"] = {}
    for unit in units:
        try:
            res = run(["systemctl", "is-active", unit], capture_output=True, text=True, timeout=10)
            state = (res.stdout or "").strip() or "unknown"
        except (OSError, subprocess.SubprocessError) as exc:
            state = f"error:{type(exc).__name__}"
        facts["services"][unit] = state
        if state != "active":
            out.append((f"service:{unit}", f"{unit} is {state}"))
    return out


def check_approvals(cfg: dict, facts: dict, now: datetime) -> list[tuple[str, str]]:
    from engine import auto_negotiator, sms_approval
    out = []
    items = [i for i in auto_negotiator.load_approvals().get("items", []) if i.get("status") == "pending"]
    ages = [(now - t).total_seconds() / 3600 for t in (_when(i.get("created")) for i in items) if t]
    facts["email_approvals_pending"] = len(items)
    facts["email_approvals_oldest_hours"] = round(max(ages), 1) if ages else 0
    facts["email_approval_ids"] = sorted(str(i.get("id")) for i in items)
    drafts = sms_approval.drafts()
    facts["sms_drafts_pending"] = len(drafts)
    facts["sms_draft_ids"] = sorted(drafts)
    for i in items:
        out.append((f"approval:email:{i.get('id')}", f"e-mail reply #{i.get('id')} waits for approval ({i.get('scenario') or i.get('kind') or 'reply'})"))
    for draft_id, d in drafts.items():
        out.append((f"approval:sms:{draft_id}", f"text draft {draft_id} to {last4(d.get('phone'))} waits for approval"))
    return out


def check_unanswered(cfg: dict, facts: dict, now: datetime) -> list[tuple[str, str]]:
    from engine import unanswered
    doc = unanswered.last_count()
    facts["unanswered"] = doc.get("count", doc.get("total"))
    at = _when(doc.get("at") or doc.get("updated") or doc.get("checked_at"))
    facts["unanswered_checked"] = at.isoformat() if at else None
    out = []
    if unanswered.watching(now) and (not at or now - at > timedelta(minutes=UNANSWERED_STALE_MINUTES)):
        out.append(("unanswered:stale", "the unanswered scan has not finished in the last 40 minutes"))
    if facts["unanswered"]:
        out.append((f"unanswered:{facts['unanswered']}", f"{facts['unanswered']} human message(s) still unanswered (mail_hub.py --unanswered)"))
    return out


def check_sms_inbound(cfg: dict, facts: dict, now: datetime) -> list[tuple[str, str]]:
    from engine import sms_approval, sms_transport
    led = sms_transport.ledger()
    waiting = sms_approval.pending_phones()
    rows = [r for r in led.stuck_threads(now, min_age=timedelta(minutes=INBOUND_OVERDUE_MINUTES), max_age=timedelta(hours=72))
            if r["from_phone"] not in waiting]
    facts["sms_inbound_unanswered"] = len(rows)
    return [(f"sms:{r['provider']}:{r['event_id']}", f"text from {last4(r['from_phone'])} at {r['received_at']} has no answer and no draft")
            for r in rows]


def check_locks(cfg: dict, facts: dict) -> list[tuple[str, str]]:
    from engine import send_lockdown, sms_transport
    out = []
    probe = send_lockdown.stop_reason(["watch-probe@example.invalid"])
    facts["email_stop_list"] = "unreadable" if probe else "readable"
    if probe:
        out.append(("lock:email-stop-list", probe))
    led = sms_transport.ledger()
    facts["operator_only"] = {}
    for phone in cfg.get("operator_only") or []:
        why = send_lockdown.sms_block(phone, "watch-probe")
        facts["operator_only"][last4(phone)] = "locked" if why else "OPEN"
        if not why:
            out.append((f"lock:operator-only:{last4(phone)}", f"{last4(phone)} is NOT on the operator-only lock: automated texts could reach it"))
        try:
            led.is_suppressed(phone)
        except Exception as exc:                                             # noqa: BLE001
            out.append((f"lock:sms-stop-list:{last4(phone)}", f"SMS stop list unreadable ({type(exc).__name__})"))
    return out


def _key_problem(deal: Any, match: str, contract: bool) -> str:
    """v8.2.16: why a configured deal key is the wrong record ("" = it is the watched deal). Fail closed: a DEAD row, a title /
    paperwork thread, a street that doesn't hold the match words, or (for a contract watch) a record with no signed contract."""
    from engine import deal_ledger
    if not isinstance(deal, dict):
        return "key_missing"
    closed = {"DEAD", "ASSIGNED_CLOSED", "CLOSED", "CANCELLED", "CANCELED"}
    if str(deal.get("stage") or "").upper() in closed or str(deal.get("status") or "").upper() in closed:
        return "dead"
    if deal_ledger.admin_thread(deal):
        return "admin_record"
    words = match.lower().split()
    if words and not all(w in str(deal.get("street") or "").lower() for w in words):
        return "street_mismatch"
    if contract and not deal_ledger.contracted(deal):
        return "not_a_contract"
    return ""


def _deal_for(match: str, key: str = "", contract: bool = False) -> tuple[str | None, dict | None, str]:
    """v8.2.15: an exact deal key wins; else one live (not DEAD) deal whose street holds every match word. v8.2.16: a configured key never
    falls back to a street match, and a key that resolves to an inappropriate record is reported (key_invalid:<why>), never watched."""
    from engine import deal_ledger
    deals = deal_ledger.doc().get("deals") or {}
    if key:
        why = _key_problem(deals.get(key), match, contract)
        return (key, deals[key], "") if not why else (None, None, why)
    words = match.lower().split()
    if not words:
        return None, None, "no_match_words"
    hits = [(k, d) for k, d in deals.items()
            if isinstance(d, dict) and str(d.get("stage") or "").upper() != "DEAD"
            and all(w in str(d.get("street") or "").lower() for w in words)]
    if len(hits) != 1:
        return None, None, "ambiguous" if hits else "missing"
    return hits[0][0], hits[0][1], ""


def buyer_status(deal: dict) -> dict[str, Any]:
    """v8.2.16 (operator: "Hamilton must never display a secured buyer solely because someone confirmed a confidentiality or introduction
    condition"): non-circumvention confirmations, written price commitments and price commitments with proof of funds are counted apart.
    `secured` needs a committed price AND proof of funds on file; a confirmation alone is never a buyer."""
    from engine import dispo_ladder, offer_ladder
    confirmed = len(dispo_ladder.unique_confirmed(deal))               # confirmed_buyers() already leaves out rows with a committed price
    committed = sum(1 for b in (deal.get("buyers") or {}).values()
                    if isinstance(b, dict) and not b.get("withdrawn") and b.get("anti_circumvention_confirmed")
                    and dispo_ladder._amount(b.get("committed_price")))
    pof = offer_ladder.committed_with_pof(deal)
    return {"confirmed_non_circumvention_only": confirmed, "committed_price": committed, "committed_with_pof": 1 if pof else 0,
            "secured": bool(pof), "label": ("buyer committed with proof of funds" if pof else
                                            "price committed, no proof of funds yet" if committed else
                                            "NO BUYER COMMITTED" + (f" ({confirmed} confirmed non-circumvention only)" if confirmed else ""))}


def check_deals(cfg: dict, facts: dict, now: datetime, memo: dict) -> list[tuple[str, str]]:
    from engine import verified_copy
    out = []
    facts["deals"] = {}
    for spec in cfg.get("deals") or []:
        label = str(spec.get("label") or "deal")
        contract = bool(spec.get("contract", spec.get("verified_copy_only")))
        key, deal, why = _deal_for(str(spec.get("match") or ""), str(spec.get("key") or ""), contract)
        if not deal:
            if spec.get("key"):
                out.append((f"deal:{label}:key_invalid:{why}", f"{label}: the configured deal key is not the watched deal ({why}); "
                            "nothing is reported for it until the key is fixed"))
            else:
                out.append((f"deal:{label}:missing", f"{label}: no single deal matches the watch entry ({why})"))
            continue
        actions = [a for a in (deal.get("actions") or {}).values() if isinstance(a, dict)]
        pending = [a for a in actions if a.get("status") in ("pending", "reserved")]
        sent = sorted(str(a.get("updated") or a.get("claimed_at") or "") for a in actions if a.get("status") == "sent")
        info = {"stage": deal.get("stage"), "verified_copy_only": bool(deal.get("verified_copy_only")),
                "pending_actions": len(pending), "sent_actions": len(sent), "last_sent": sent[-1] if sent else None,
                "key": key, "buyers": buyer_status(deal)}
        facts["deals"][label] = info
        if spec.get("verified_copy_only") and not verified_copy.guarded(deal):
            out.append((f"deal:{label}:unguarded", f"{label}: verified-facts-only guard is OFF on the deal"))
        bad = [a for a in pending if verified_copy.problems(str(a.get("body") or ""), deal)]
        if bad:
            out.append((f"deal:{label}:stale-copy:{len(bad)}", f"{label}: {len(bad)} pending action(s) carry unsupported claims (dispatch retires them)"))
        seen = (memo.get("deal_sent") or {}).get(label)
        if info["last_sent"] and info["last_sent"] != seen:
            out.append((f"deal:{label}:sent:{info['last_sent']}", f"{label}: an automated action went out at {info['last_sent']}"))
        memo.setdefault("deal_sent", {})[label] = info["last_sent"]
        if deadline := _when(spec.get("deadline")):
            hours = (deadline - now).total_seconds() / 3600
            info["deadline_hours_left"] = round(hours, 1)
            for mark in sorted(DEADLINE_WARN_HOURS):
                if 0 < hours <= mark:
                    out.append((f"deal:{label}:deadline:{mark}",
                                f"{label}: {spec.get('deadline_name') or 'deadline'} in {hours:.0f} h ({deadline.isoformat()})"))
                    break
            if hours <= 72 and not info["buyers"]["secured"]:
                out.append((f"deal:{label}:no-committed-buyer", f"{label}: {info['buyers']['label']}, "
                            f"{spec.get('deadline_name') or 'deadline'} in {max(hours, 0):.0f} h"))
            if hours <= 0:
                out.append((f"deal:{label}:deadline:passed", f"{label}: {spec.get('deadline_name') or 'deadline'} has passed"))
    return out


def run_checks(now: datetime, cfg: dict, memo: dict, *, run=subprocess.run) -> tuple[dict, list[tuple[str, str]]]:
    facts: dict[str, Any] = {"at": now.isoformat()}
    problems: list[tuple[str, str]] = []
    steps = (("services", lambda: check_services(cfg, facts, run)), ("approvals", lambda: check_approvals(cfg, facts, now)),
             ("unanswered", lambda: check_unanswered(cfg, facts, now)), ("sms_inbound", lambda: check_sms_inbound(cfg, facts, now)),
             ("locks", lambda: check_locks(cfg, facts)), ("deals", lambda: check_deals(cfg, facts, now, memo)))
    for name, step in steps:
        try:
            problems.extend(step())
        except Exception as exc:                                             # noqa: BLE001 - a failing check is a finding, never a crash
            problems.append((f"check:{name}", f"the {name} check failed ({type(exc).__name__})"))
    return facts, problems


def new_problems(problems: list[tuple[str, str]], memo: dict, now: datetime) -> list[tuple[str, str]]:
    """The problems not reported in the last REPEAT_HOURS; memo['alerted'] is updated (codes no longer present are dropped)."""
    alerted = memo.get("alerted") or {}
    fresh = []
    for code, text in problems:
        last = _when(alerted.get(code))
        if not last or now - last >= timedelta(hours=REPEAT_HOURS):
            fresh.append((code, text))
            alerted[code] = now.isoformat()
    memo["alerted"] = {c: t for c, t in alerted.items() if c in {p[0] for p in problems}}
    return fresh


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", required=True)
    ap.add_argument("--dry-run", action="store_true", help="print, alert nobody, write nothing")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--now")
    a = ap.parse_args(argv)
    try:
        from core.config import load_dotenv                                  # the alert sender reads its mailbox from .env
        load_dotenv()
    except Exception:                                                        # noqa: BLE001
        pass
    now = _when(a.now) if a.now else datetime.now(timezone.utc)
    cfg = desk_state.read(config_path(), {}) or {}
    if (until := _when(cfg.get("until"))) and now >= until:
        print(json.dumps({"watch": "ended", "until": until.isoformat()}))
        return 0
    memo = desk_state.read(memo_path(), {}) or {}
    facts, problems = run_checks(now, cfg, memo)
    fresh = new_problems(problems, memo, now)
    facts.update(problems=len(problems), new=len(fresh), codes=[c for c, _ in problems])
    if a.json or a.dry_run:
        print(json.dumps(facts, indent=1, default=str))
    else:
        print(json.dumps({"problems": len(problems), "new": len(fresh)}))
    if a.dry_run:
        return 0
    desk_state.atomic(status_path(), json.dumps(facts, indent=1, default=str) + "\n")
    if fresh:
        from engine import desk_alerts
        body = "\n".join(["Weekend watch (read-only; nothing was sent to anyone):", ""] + [f"- {t}" for _, t in fresh]
                         + ["", f"All open problems: {len(problems)}. Status file: state/deal_watch_status.json"])
        try:
            ok = desk_alerts.emit("DEAL-WATCH", f"{len(fresh)} new", body) is not False
        except Exception as exc:                                             # noqa: BLE001 - re-alert on the next run
            print(f"alert failed: {type(exc).__name__}", file=sys.stderr)
            ok = False
        if not ok:
            for code, _ in fresh:
                memo["alerted"].pop(code, None)
    desk_state.atomic(memo_path(), json.dumps(memo, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
