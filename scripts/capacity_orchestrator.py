#!/usr/bin/env python3
"""The 24/7 capacity orchestrator: research output follows the sending capacity (operator 2026-12-04). One decision per run, from a
systemd timer (wholesale-orchestrator.timer, every 10 minutes; a run that is still working is never started twice).

Shifts (Eastern):
  NIGHT 8 PM - 8 AM   heavy sourcing: refill the queue until the verified eligible depth is at least max(300, 2 x the next send day's
                      11-mailbox ceiling), then buyer discovery / enrichment once a night.
  DAY 8:30 AM - 7:30 PM  (a blitz round, every 2 hours, comes before sourcing; between rounds the refills go on) the sender and the reply engine own P0 (replies, always first) and P2 (outreach up to the ramp ceiling);
                      this adds P1 and P3: a P1_BUYER_BLITZ directive (state/priority_directives.json) for a deal with fewer than
                      its wanted buyers gets a buyer round before any seller sourcing; otherwise a light refill, at most
                      hourly, only while the eligible depth is under what is left of today's ceiling.
  HANDOVER 8:00-8:30 and 7:30-8:00  nothing heavy.

It never sends, signs or releases anything: it only runs the refill / enrichment code (which applies the sender's own gates) and
writes state/orchestrator_status.json (read by /desk). Verifier credits under VERIFIER_FLOOR log one ops mail a day.

    python scripts/capacity_orchestrator.py --tick        one decision (the timer)
    python scripts/capacity_orchestrator.py --status      the current numbers, nothing run"""
from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
import time
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

import national_autopilot as na                                # noqa: E402

ET = na.ET
DEAL_FLOOR = 350
REFILL_TRIGGER_DAYS = 2.5               # v7.6: auto-refill trigger whenever fresh supply drops below 2.5 sending days
OFFMARKET_SUPPLY_TRIGGER_DAYS = 2.0     # v8.0: auto-trigger $0-API Midwest open-data distress feeder below 2.0 days
NIGHT_FLOOR = 600
NIGHT_MULTIPLE = 3.0                    # v6.2c-2: 3 sending days of never-e-mailed leads (engine/supply.SUPPLY_DAYS)
NIGHT_REFILL_SECONDS = 35 * 60
DAY_REFILL_SECONDS = 12 * 60
DAY_REFILL_EVERY = timedelta(minutes=60)
SUPPLY_COOLDOWN = timedelta(minutes=20)     # short retry when thin above floor; never locks out below DEAL_FLOOR
PROVIDER_COOLDOWN = timedelta(hours=6)      # the listing provider refused or rate-limited us
BLITZ_EVERY = timedelta(hours=2)
BLITZ_MIN_BUYERS = 5
PARTNER_FLOOR = 80
PARTNER_TARGET = 200
VERIFIER_FLOOR = 100
STATUS_PATH = ROOT / "state" / "orchestrator_status.json"
DIRECTIVES_PATH = ROOT / "state" / "priority_directives.json"


def shift(now: datetime) -> str:
    t = now.astimezone(ET).time()
    if t >= dtime(21, 0) or t < dtime(8, 0):
        return "NIGHT"
    if dtime(8, 0) <= t < dtime(21, 0):
        return "DAY"
    return "HANDOVER"


def next_send_day(now: datetime) -> datetime:
    """Noon of the next day that sends cold mail (Sunday doesn't). Before 5:30 PM on a sending day the "next" day is still tomorrow."""
    day = now.astimezone(ET) + timedelta(days=1 if now.astimezone(ET).hour >= 8 else 0)
    while day.weekday() == 6:
        day += timedelta(days=1)
    return day.replace(hour=12, minute=0, second=0, microsecond=0)


def ceiling(st: dict[str, Any], when: datetime) -> int:
    """All mailboxes' cold caps at `when` (a paused mailbox counts zero)."""
    return sum(na.account_cap(a, st, when) for a in na.load_accounts() if not na.pause_active(st, when, a.id))


def sent_today(st: dict[str, Any], now: datetime) -> int:
    start = now.astimezone(ET).replace(hour=0, minute=0, second=0, microsecond=0)
    out = 0
    for rec in st.get("sends") or []:
        ts = na.parse_iso(rec.get("timestamp"))
        if ts and ts >= start and str(rec.get("status")) != "sending" and not na.is_warm(rec) and rec.get("kind") not in na.followups.STAGES:
            out += 1
    return out


def night_target(st: dict[str, Any], now: datetime) -> int:
    return max(NIGHT_FLOOR, math.ceil(NIGHT_MULTIPLE * ceiling(st, next_send_day(now))))


def day_target(st: dict[str, Any], now: datetime) -> int:
    from engine import supply
    return max(DEAL_FLOOR, 2 * ceiling(st, now), supply.target(ceiling(st, next_send_day(now))))


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def blitz_directives(raw: Any) -> list[dict[str, Any]]:
    """The active buyer-blitz flags. Accepts {"directives": [...]}, a list, or one object; a directive is active unless it says
    active false or status done / closed / cancelled."""
    rows = raw.get("directives", [raw]) if isinstance(raw, dict) else raw if isinstance(raw, list) else []
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        kind = " ".join(str(row.get(k) or "") for k in ("type", "mode", "directive", "priority")).upper()
        if "BUYER_BLITZ" not in kind:
            continue
        if row.get("active") is False or str(row.get("status") or "").lower() in {"done", "closed", "cancelled", "inactive"}:
            continue
        out.append(row)
    return out


def matched_buyers(directive: dict[str, Any], registry: list[dict[str, Any]]) -> int:
    """Registry buyers with an e-mail whose market or buy box names the directive's ZIP (or, with no ZIP, its market)."""
    zips = [str(z) for z in ([directive.get("zip")] + list(directive.get("zips") or [])) if z]
    market = str(directive.get("market") or "").split(",")[0].strip().lower()
    n = 0
    for b in registry:
        text = f"{b.get('market', '')} {b.get('box', '')}".lower()
        if b.get("email") and (any(z in text for z in zips) if zips else (market and market in text)):
            n += 1
    return n


def hungry_blitz(now: datetime) -> dict[str, Any] | None:
    registry = read_json(ROOT / "state" / "verified_buyers.json", {}) or {}
    rows = registry.get("buyers") if isinstance(registry, dict) else registry
    for d in blitz_directives(read_json(DIRECTIVES_PATH, None)):
        have = matched_buyers(d, rows or [])
        need = int(d.get("min_buyers") or d.get("needed") or BLITZ_MIN_BUYERS)
        if have < need:
            return {**d, "matched": have, "min_buyers": need}
    return None


def verifier_credits() -> dict[str, Any]:
    """Known balances (MyEmailVerifier, Emailable, MillionVerifier). CampaignKit publishes no balance read."""
    import requests

    from core.config import load_dotenv
    from engine import email_verifier as ev
    load_dotenv()
    out: dict[str, Any] = {"emailable": ev.remaining_credits("emailable"), "millionverifier": ev.remaining_credits("millionverifier")}
    key = os.environ.get("MEV_API_KEY", "").strip()
    out["myemailverifier"] = None
    if key:
        try:
            data = requests.get(f"https://client.myemailverifier.com/verifier/getcredits/{key}", timeout=20).json()
            out["myemailverifier"] = float(data.get("credits")) if data.get("status") else None
        except (requests.RequestException, ValueError, TypeError):
            pass
    configured = []
    for name, env, _ in ev.providers():
        credential = os.getenv(env, "").strip()
        if not credential:
            continue
        configured.append(name)
        if name == "campaignkit":
            out[name] = 0.0 if ev.zero_balance(name, credential) else "active (balance unavailable)"
        elif isinstance(out.get(name), (int, float)):
            ev.note_balance(name, credential, out[name])
        elif ev.zero_balance(name, credential):
            out[name] = 0.0
    out["configured"] = configured
    out["known_total"] = sum(v for v in out.values() if isinstance(v, (int, float)))
    return out


def credit_alert(status: dict[str, Any], credits: dict[str, Any], now: datetime) -> bool:
    day = now.astimezone(ET).date().isoformat()
    # Missing balances are unknown. Record low-water telemetry without an operator message.
    configured = credits.get("configured", [])
    exhausted = bool(configured) and all(credits.get(name) == 0 for name in configured)
    if exhausted:
        from engine.desk_alerts import emit
        emit("API_OR_AUTH_EXHAUSTED","email-verifiers","All configured email verification providers report zero available credits.")
    if credits.get("known_total",0) >= VERIFIER_FLOOR or status.get("credit_alert_day")==day:
        return False
    status["credit_alert_day"] = day
    return True


def _run(args: list[str], seconds: int) -> dict[str, Any]:
    """One CLI step as its own process; only counts come back."""
    try:
        done = subprocess.run([sys.executable, *args], cwd=str(ROOT), capture_output=True, text=True, timeout=seconds)
    except subprocess.TimeoutExpired:
        return {"step": args[0], "error": "timeout"}
    tail = (done.stdout or "").strip().splitlines()
    try:
        counts = json.loads(done.stdout)
    except ValueError:
        counts = {"line": tail[-1][:300] if tail else ""}
    return {"step": " ".join(a for a in args if not a.startswith("/")), "exit": done.returncode, "counts": counts}


def refill_once(now: datetime, target: int, max_new: int, budget: int) -> dict[str, Any]:
    from engine import free_lead_sourcing as fls
    with fls._refill_lock() as mine:
        if not mine:
            return {"skipped": "another refill is running"}
        try:
            ctx = fls._context(True)
        except fls.SentUnreadable:
            return {"error": "sent_unreadable"}
        counts = fls.refill(now, target_depth=target, max_new=max_new, live=True, budget_seconds=budget, ctx=ctx)
        p_refill = fls.refill_partners(now, target=PARTNER_TARGET, min_floor=PARTNER_FLOOR, ctx=ctx)
        from engine import anthropic_dispo_brain as brain, research_inbox
        if counts.get("eligible_after",0) < target:
            try:
                counts["deep_research"] = brain.refill_market(now)
            except (OSError, ValueError) as exc:
                counts["deep_research_error"] = type(exc).__name__
        inbox = research_inbox.process_inbox(now, budget_seconds=min(180, budget), live=True)
        counts["inbox"] = inbox
        counts["appended_deals"] = int(counts.get("appended") or 0) + int(inbox.get("appended_deals") or 0)
        counts["appended_partners"] = int(p_refill.get("appended") or 0) + int(inbox.get("appended_partners") or 0)
        counts["appended"] = counts["appended_deals"] + counts["appended_partners"]
        if inbox.get("appended_deals"):
            counts["eligible_after"] = fls.eligible_depth(ctx, now, target)
        counts.update(fls.rerank(now))
        return counts


def buyer_round(markets: list[str] | None = None) -> list[dict[str, Any]]:
    extra = ["--markets", *markets] if markets else []
    script = str(ROOT / "scripts" / "enrich_buyers.py")
    return [_run([script, "--discover", "--apply", "--limit", "20", *extra, "--json"], 1500),
            _run([script, "--registry", "--apply", "--limit", "20", "--json"], 900),
            _run([script, "--partners", "--apply", "--limit", "12", "--json"], 900)]


def quick_buyer_round(markets: list[str]) -> list[dict[str, Any]]:
    """v6.0 item 1: a short sourcing + verification round for the active metros under their buyer target (10 before a contract, 15 after),
    run every cycle while any is short. Smaller limits and timeouts than the full round, so the cycle stays near 10 minutes."""
    script = str(ROOT / "scripts" / "enrich_buyers.py")
    extra = ["--markets", *markets] if markets else []
    return [_run([script, "--discover", "--apply", "--limit", "8", *extra, "--json"], 300),
            _run([script, "--registry", "--apply", "--limit", "8", "--json"], 180),
            _run([script, "--partners", "--apply", "--limit", "6", "--json"], 180)]


PRIORITY_ROUND = True       # v7.0d: the active-deal metros under 10 buyers get their own discovery round first, every cycle


def priority_buyer_round(markets: list[str]) -> list[dict[str, Any]]:
    """v7.0d: discovery (deed records, then the city web search where a metro has no allowed source or its source named no company) and
    verification for ONLY the metros with a live deal and fewer than 10 contactable buyers, ahead of the general round, with more room."""
    script = str(ROOT / "scripts" / "enrich_buyers.py")
    return [_run([script, "--discover", "--apply", "--limit", "12", "--markets", *markets, "--json"], 420),
            _run([script, "--partners", "--apply", "--limit", "8", "--json"], 180)]


def priority_shortfall(now: datetime) -> list[dict[str, Any]]:
    """engine/buyer_targets.priority_metros; [] when unreadable."""
    try:
        from engine import buyer_targets
        return buyer_targets.priority_metros(now, fresh=True)
    except Exception:                                                # noqa: BLE001
        return []


SOURCING_ROUND = True       # v7.0e: a lower-priority buyer round for the metros we pull sellers in that have fewer than 10 buyers
SOURCING_EVERY_MINUTES = 60
SOURCING_METROS = 3


def sourcing_buyer_round(markets: list[str]) -> list[dict[str, Any]]:
    """v7.0e: discovery + verification for the seller-sourcing metros under 10 buyers, smaller than the priority round (same scripts, same
    budget caps and verifier)."""
    script = str(ROOT / "scripts" / "enrich_buyers.py")
    return [_run([script, "--discover", "--apply", "--limit", "6", "--markets", *markets, "--json"], 240)]


def sourcing_shortfall(now: datetime, exclude: set[str]) -> list[dict[str, Any]]:
    """engine/buyer_targets.seller_sourcing_metros; [] when unreadable."""
    try:
        from engine import buyer_targets
        return buyer_targets.seller_sourcing_metros(now, exclude=exclude)
    except Exception:                                                # noqa: BLE001
        return []


def sourcing_pick(rows: list[dict[str, Any]], now: datetime) -> list[str]:
    """Up to SOURCING_METROS metros, the busiest first and the rest rotated by the hour so every short metro gets a turn."""
    names = [m["metro"].lower() for m in rows]
    if len(names) <= SOURCING_METROS:
        return names
    head, tail = names[:1], names[1:]
    shift = now.hour % len(tail)
    return head + (tail[shift:] + tail[:shift])[:SOURCING_METROS - 1]


def metro_shortfall(now: datetime) -> list[dict[str, Any]]:
    """The active metros below target (engine/buyer_targets); [] when unreadable."""
    try:
        from engine import buyer_targets
        return buyer_targets.under_target(now, fresh=True)
    except Exception:                                                # noqa: BLE001
        return []


def blitz_round(market: str) -> list[dict[str, Any]]:
    """One runner for a blitz: engine.priority_directives --run (it holds its own lock and exits 0 when another run has it). While that
    flag doesn't exist (argparse exits 2) or the run fails, the buyer round for that market runs here."""
    done = _run(["-m", "engine.priority_directives", "--run"], 1800)
    if done.get("exit") == 0:
        return [done]
    return buyer_round([market] if market else None)


DISPLAY_CAP = 5000                                                    # v7.0b: the /desk eligible count (uncapped in practice)


def eligible_now(now: datetime, target: int) -> int | None:
    from engine import free_lead_sourcing as fls
    try:
        ctx = fls._context(True)
    except fls.SentUnreadable:
        return None
    return fls.eligible_depth(ctx, now, target)


def partners_now(now: datetime, target: int = PARTNER_TARGET) -> int | None:
    from engine import free_lead_sourcing as fls
    try:
        ctx = fls._context(True)
    except fls.SentUnreadable:
        return None
    return fls.partner_queue_depth(ctx, now, target)


def _since(status: dict[str, Any], key: str, now: datetime) -> timedelta:
    at = na.parse_iso(status.get(key))
    return now.astimezone(ET) - at.astimezone(ET) if at else timedelta(days=365)


def supply_days(eligible: int, st: dict[str, Any], now: datetime) -> float:
    from engine import supply
    return float(supply.summary(eligible, ceiling(st, next_send_day(now)))["days"])


def _record_refill(status: dict[str, Any], counts: dict[str, Any], now: datetime, *, urgent: bool = False) -> None:
    status["last_refill_at"] = na.utc_iso(now)
    status["last_refill"] = {k: v for k, v in counts.items() if isinstance(v, (int, str, bool)) and k not in ("budget",)}
    provider = str(counts.get("provider") or "")
    eligible_after = int(counts.get("eligible_after") if counts.get("eligible_after") is not None else status.get("eligible") or 0)
    if eligible_after < DEAL_FLOOR or urgent:
        # Never lock out refills when below DEAL_FLOOR (350) or supply < REFILL_TRIGGER_DAYS (2.5 days): retry continuously.
        status.pop("refill_wait_until", None)
    elif provider in ("refused", "rate_limited", "paused", "failing"):
        status["refill_wait_until"] = na.utc_iso(now + PROVIDER_COOLDOWN)
    elif int(counts.get("appended") or 0) < 3 and not counts.get("skipped"):
        status["refill_wait_until"] = na.utc_iso(now + SUPPLY_COOLDOWN)
    else:
        status.pop("refill_wait_until", None)


def decide(now: datetime, status: dict[str, Any], *, eligible: int, st: dict[str, Any]) -> dict[str, Any]:
    """The one thing to do now (pure: no side effects)."""
    kind = shift(now)
    remaining = max(0, ceiling(st, now) - sent_today(st, now))
    target = night_target(st, now) if kind == "NIGHT" else max(day_target(st, now), remaining)
    urgent = eligible < DEAL_FLOOR or (REFILL_TRIGGER_DAYS > 0 and supply_days(eligible, st, now) < REFILL_TRIGGER_DAYS)
    blitz = hungry_blitz(now)
    plan: dict[str, Any] = {"shift": kind, "target": target, "remaining_today": remaining, "action": "idle", "urgent_refill": urgent}
    if blitz:
        plan["blitz"] = {k: blitz.get(k) for k in ("market", "zip", "matched", "min_buyers")}
        if _since(status, "last_blitz_at", now) >= BLITZ_EVERY:
            return {**plan, "mode": "P1_BUYER_BLITZ", "action": "buyer_blitz"}      # the round goes first; no sourcing with it
    # Between blitz rounds the normal work goes on: a blitz that can't find its buyers must never starve the mailboxes.
    plan["mode"] = "NIGHT_RESEARCH" if kind == "NIGHT" else "P2_SEND"
    if eligible < target or urgent:
        plan["action"] = "refill"
        if kind != "NIGHT":
            plan["mode"] = "P3_TOP_UP"
    elif kind == "NIGHT" and status.get("last_buyer_night") != (now.astimezone(ET) - timedelta(hours=8)).date().isoformat():
        plan["action"] = "buyers"
    return plan


SMS_REFILL_LOCK_TTL = timedelta(minutes=30)


def _clear_stale_sms_lock(lock_path: Path, now: datetime) -> bool:
    """Break .sms-refill.lock when an earlier worker died/stalled past SMS_REFILL_LOCK_TTL."""
    try:
        st = lock_path.stat()
    except OSError:
        return False
    age = now.timestamp() - float(st.st_mtime)
    if age < SMS_REFILL_LOCK_TTL.total_seconds():
        return False
    try:
        lock_path.unlink()
        return True
    except OSError:
        return False


def refill_sms(now: datetime, *, force=False) -> dict[str, Any]:
    from engine import desk_state, free_lead_sourcing as fls
    lock_path = desk_state.directory() / ".sms-refill.lock"
    with desk_state.lock(lock_path, blocking=force) as own:
        if not own:
            if not _clear_stale_sms_lock(lock_path, now):
                return {"held": "SMS refill already running"}
            with desk_state.lock(lock_path, blocking=force) as retry_own:
                if not retry_own:
                    return {"held": "SMS refill already running"}
                return _run_sms_refill(now, force=force)
        return _run_sms_refill(now, force=force)


def _run_sms_refill(now: datetime, *, force: bool = False) -> dict[str, Any]:
    from engine import desk_state, free_lead_sourcing as fls
    lock_path = desk_state.directory() / ".sms-refill.lock"
    try:
        lock_path.write_text(f"{os.getpid()}|{now.isoformat()}\n", encoding="utf-8")
    except OSError:
        pass
    result = fls.refill_sms_pool(now, force=force)
    if result["pending"] >= fls.SMS_QUEUE_FLOOR:
        return result
    market, listings = fls.discover_sms_listings(now)
    sourced = fls.refill_sms_pool(now, listings=listings)
    sourced["added"] += result["added"]
    return {**sourced, "market_checked": market}


def _research_buyers(now: datetime, status: dict[str, Any]) -> None:
    worked: set[str] = set()
    short = metro_shortfall(now)
    prio = priority_shortfall(now) if PRIORITY_ROUND else []
    status["priority_metros"] = [{k: m.get(k) for k in ("metro", "state", "have", "deals", "negotiating", "hunting")} for m in prio[:8]]
    if short:                                                    # v6.0 item 1: every cycle while a metro is short of buyers
        status["metro_targets"] = [{k: m.get(k) for k in ("metro", "state", "have", "target", "hunting")} for m in short[:12]]
        status["last_metro_buyers_at"] = na.utc_iso(now)
    if prio:                                                     # v7.0d / v7.0e: open-negotiation metros under 10 buyers go first
        names = [m["metro"].lower() for m in prio[:4]]
        worked |= set(names)
        status["last_priority_buyers"] = priority_buyer_round(names)
    if short:
        rest = [m["metro"].lower() for m in short if m["metro"].lower() not in worked]
        picked = (rest or [m["metro"].lower() for m in short])[:6]
        worked |= set(picked)
        status["last_metro_buyers"] = quick_buyer_round(picked)
    if SOURCING_ROUND and _since(status, "last_sourcing_buyers_at", now) >= timedelta(minutes=SOURCING_EVERY_MINUTES):
        rows = sourcing_shortfall(now, worked)                   # v7.0e: lower priority, at most hourly, after the live-deal metros
        status["sourcing_metros"] = [{k: m.get(k) for k in ("metro", "state", "have", "queued", "sent")} for m in rows[:8]]
        if rows:
            status["last_sourcing_buyers_at"] = na.utc_iso(now)
            status["last_sourcing_buyers"] = sourcing_buyer_round(sourcing_pick(rows, now))


def tick(now: datetime) -> dict[str, Any]:
    from core.config import load_dotenv
    load_dotenv()
    status = read_json(STATUS_PATH, {}) or {}
    from engine import sms_transport
    if sms_transport.mode() == "a2p_live":
        status["sms"] = refill_sms(now)
    st = na.load_state()
    kind = shift(now)
    goal = night_target(st, now) if kind == "NIGHT" else day_target(st, now)
    eligible = eligible_now(now, max(goal, 1))
    verified_empty = eligible == 0
    if eligible is None:
        eligible = int(status.get("eligible") or 0)
    # v7.0b: the planning count stops at the goal (past it nothing is sourced), so /desk showed "12 eligible" at night while 243 were
    # sendable. The display count runs the same check uncapped (to DISPLAY_CAP) whenever the planning count hit its cap.
    eligible_live = eligible
    if eligible >= max(goal, 1):
        try:
            got = eligible_now(now, DISPLAY_CAP)
            eligible_live = eligible if got is None else got
        except Exception:                                              # noqa: BLE001 - the display count never stops the loop
            eligible_live = eligible
    eligible_partners = partners_now(now, PARTNER_TARGET)
    if eligible_partners is None:
        eligible_partners = int(status.get("eligible_partners") or 0)
    plan = decide(now, status, eligible=eligible, st=st)
    if plan["action"] == "idle" and eligible_partners < PARTNER_FLOOR:
        plan["action"] = "partners"
    status.update(shift=plan["shift"], mode=plan["mode"], target=plan["target"], eligible=eligible, eligible_deals=eligible, eligible_live=eligible_live,
                  eligible_partners=eligible_partners, partner_target=PARTNER_TARGET, remaining_today=plan["remaining_today"],
                  today_ceiling=ceiling(st, now), next_ceiling=ceiling(st, next_send_day(now)), sent_today=sent_today(st, now),
                  action=plan["action"], blitz=plan.get("blitz"), updated_at=na.utc_iso(now))
    write_status(status)
    # Only a measured zero moves refill ahead of routine discovery. Explicit blitzes still win.
    refill_first = verified_empty and plan["action"] == "refill"
    if plan["action"] == "buyer_blitz":
        market = str((plan.get("blitz") or {}).get("market") or "").split(",")[0].strip().lower()
        status["last_blitz_at"] = na.utc_iso(now)
        status["last_buyers"] = blitz_round(market)
    elif not refill_first:
        _research_buyers(now, status)
    if eligible < plan["target"] or plan.get("urgent_refill"):
        night = plan["shift"] == "NIGHT"
        urgent = eligible < DEAL_FLOOR or bool(plan.get("urgent_refill"))
        max_new = min(100, max(1, plan["target"] - eligible)) if (night or urgent) else 60
        budget_s = NIGHT_REFILL_SECONDS if night else (20 * 60 if urgent else DAY_REFILL_SECONDS)
        counts = refill_once(now, plan["target"], max_new, budget_s)
        _record_refill(status, counts, now, urgent=urgent)
        if "eligible_after" in counts:
            status["eligible"] = counts["eligible_after"]
            status["eligible_deals"] = counts["eligible_after"]
        # Off-market $0-API distress feeder whenever MLS supply drops below 2.0 days
        cur_days = supply_days(int(status.get("eligible") or 0), st, now)
        if cur_days < OFFMARKET_SUPPLY_TRIGGER_DAYS:
            try:
                from engine import free_lead_sourcing as fls
                om = fls.ingest_open_data_distress_supply(now, max_new=30, deadline=time.monotonic() + 90)
                status["offmarket_supply"] = om
                if int(om.get("ingested") or 0) > 0:
                    recheck = eligible_now(now, max(goal, 1))
                    if recheck is not None:
                        status["eligible"] = recheck
                        status["eligible_deals"] = recheck
            except Exception as exc:  # noqa: BLE001
                status["offmarket_supply"] = {"error": type(exc).__name__}
        after_p = partners_now(now, PARTNER_TARGET)
        if after_p is not None:
            status["eligible_partners"] = after_p
    if refill_first:
        write_status(status)  # persist refill progress before slow discovery subprocesses
        _research_buyers(now, status)
    today_et = now.astimezone(ET).date().isoformat()
    if status.get("last_detroit_leaderboard_day") != today_et:
        try:
            import enrich_buyers as eb
            lb_res = eb.sync_detroit_leaderboard_buyers(now, limit=30)
            status["detroit_leaderboard"] = lb_res
            if "error" not in lb_res:
                status["last_detroit_leaderboard_day"] = today_et
        except Exception as exc:  # noqa: BLE001
            status["detroit_leaderboard"] = {"error": type(exc).__name__}
    # The independent leaderboard sync must never consume the scheduled action.
    if plan["action"] == "partners":
        from engine import free_lead_sourcing as fls
        p_res = fls.refill_partners(now, target=PARTNER_TARGET, min_floor=PARTNER_FLOOR)
        status["eligible_partners"] = int(p_res.get("eligible_after") or status["eligible_partners"])
        if status["eligible_partners"] < PARTNER_FLOOR:
            status["last_buyers"] = buyer_round()
            p_res2 = fls.refill_partners(now, target=PARTNER_TARGET, min_floor=PARTNER_FLOOR)
            status["eligible_partners"] = int(p_res2.get("eligible_after") or status["eligible_partners"])
    elif plan["action"] == "buyers":
        status["last_buyer_night"] = (now.astimezone(ET) - timedelta(hours=8)).date().isoformat()
        status["last_buyers"] = buyer_round()
        from engine import free_lead_sourcing as fls
        p_res = fls.refill_partners(now, target=PARTNER_TARGET, min_floor=PARTNER_FLOOR)
        status["eligible_partners"] = int(p_res.get("eligible_after") or status["eligible_partners"])
    if int(status.get("eligible_partners") or 0) < PARTNER_FLOOR and plan["action"] == "refill":
        status["last_buyers"] = buyer_round()
        from engine import free_lead_sourcing as fls
        p_res2 = fls.refill_partners(now, target=PARTNER_TARGET, min_floor=PARTNER_FLOOR)
        status["eligible_partners"] = int(p_res2.get("eligible_after") or status["eligible_partners"])
    from engine import supply                                   # v6.2c-2: days of fresh supply; [SUPPLY-LOW] under 1 day
    status["supply"] = supply.summary(int(status.get("eligible") or 0), ceiling(st, next_send_day(now)))
    status["supply"]["below_trigger"] = bool(REFILL_TRIGGER_DAYS > 0 and status["supply"]["days"] < REFILL_TRIGGER_DAYS)
    supply.alarm(status["supply"], now)
    if _since(status, "credits_at", now) >= timedelta(hours=1):
        status["credits"] = verifier_credits()
        status["credits_at"] = na.utc_iso(now)
        credit_alert(status, status["credits"], now)
    status["finished_at"] = na.utc_iso(datetime.now(ET))
    write_status(status)
    return status


def write_status(status: dict[str, Any]) -> None:
    from engine import desk_state
    desk_state.atomic(STATUS_PATH, json.dumps(status, indent=2, default=str))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--tick", action="store_true")
    group.add_argument("--status", action="store_true")
    group.add_argument("--sms-refill", action="store_true")
    group.add_argument("--sms-status", action="store_true")
    args = ap.parse_args(argv)
    now = datetime.now(ET)
    if args.sms_refill or args.sms_status:
        from core.config import load_dotenv
        from engine import sms_transport
        load_dotenv()
        result = refill_sms(now, force=True) if args.sms_refill else sms_transport.status(now)
        print(json.dumps(result, indent=2))
        return 0
    if args.tick:
        s = tick(now)
        print(f"{s.get('mode')} eligible={s.get('eligible')}/{s.get('target')} action={s.get('action')} "
              f"appended={(s.get('last_refill') or {}).get('appended') if s.get('action') == 'refill' else '-'}")
        return 0
    from core.config import load_dotenv
    load_dotenv()
    st = na.load_state()
    print(json.dumps({"shift": shift(now), "today_ceiling": ceiling(st, now), "next_ceiling": ceiling(st, next_send_day(now)),
                      "night_target": night_target(st, now), "sent_today": sent_today(st, now),
                      "status_file": read_json(STATUS_PATH, {})}, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
