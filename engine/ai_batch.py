"""The Claude batch burner (2026-11-15, the operator: "$91 in Claude API credits expire in 4 days; turn them into permanent
database assets"). Four offline passes over the desk's own data, through the Message Batches API (50% price), that write
structured results into wholesaling.db so the daily engine keeps using them for free after the credits are gone:

- A `listing_ai_insights`: what one listing's own words say (rehab scope, red flags, seller motivation, units / living
  area / rents the text states, whether it can be delivered vacant);
- B `comp_ai_audit`: whether a top clone deal's comps really match the house (town line, unit count, condo vs house,
  renovated vs distressed); it can only make the desk more careful (drop comps, cap the ARV lower, hold a firm number);
- C `leads.prewritten_opener`: one Touch-1 opener per top listing that names one natural detail from the listing, used by
  `agent_outreach.build_opener` only when it still passes every copy rule at send time;
- D `partner_ai_profiles`: a roster agent's / cash buyer's buy box from their own listings or purchases, plus a 2-sentence
  partner-note opener (no address, no house price).

Spend never passes `ai_batch.budget_usd` (90): every request reserves its worst case (its input at the cache-write rate +
its full `max_tokens` at the output rate) before the batch is created, so spent + reserved stays under the budget; an
ended batch books its real usage and releases the rest. The key: env ANTHROPIC_API_KEY (a repository secret), else one
delivered by a sealed note `{"anthropic_key": "..."}` and kept only in the desk's encrypted state; it is dropped the day
after `ai_batch.until`. Runs inside the cloud desk: every desk run polls / ingests / submits (seconds), and task `burn`
loops for up to an hour. The public log gets counts and dollars only.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time as _time
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.config import settings
from db.models import SwarmState, utcnow

log = logging.getLogger(__name__)
LEDGER_KEY = "ai_batch"
KEY_KEY = "ai_batch_key"
RANK_KEY = "ai_batch_rank"
TRIED_KEY = "ai_batch_tried"   # job -> {item key: answers that were rejected / failed}
MAX_TRIES = 2                  # an item whose answer failed its checks twice is not sent again (2026-11-15: 9-20
                               # openers failing the copy rules were re-sent every desk run)
JOBS = ("A", "B", "C", "D")
# $ per million tokens, Message Batches (50% of list). Cache writes are priced at the full list input rate x 1.25 and
# cache reads at list, so a reservation is never under the real charge. Claude Opus 5.5 list: $4 in / $20 out.
PRICES = {"claude-opus-5-5": {"input": 2.0, "cache_write": 5.0, "cache_read": 0.20, "output": 10.0},
          "claude-sonnet-5-5": {"input": 1.0, "cache_write": 2.5, "cache_read": 0.10, "output": 5.0},
          "claude-haiku-5-5": {"input": 0.05, "cache_write": 0.125, "cache_read": 0.01, "output": 0.25}}


def cfg() -> dict[str, Any]:
    return dict(settings().get("ai_batch") or {})


def job_cfg(job: str) -> dict[str, Any]:
    return dict((cfg().get("jobs") or {}).get(job) or {})


def model() -> str:
    return str(cfg().get("model") or "claude-opus-5-5")


def prices(m: str | None = None) -> dict[str, float]:
    return PRICES.get(m or model(), PRICES["claude-opus-5-5"])


# -- state ------------------------------------------------------------------------------------------------------------
def _get(session: Session, key: str) -> dict[str, Any]:
    st = session.get(SwarmState, key)
    return dict(st.value_json or {}) if st else {}


def _put(session: Session, key: str, value: dict[str, Any]) -> None:
    st = session.get(SwarmState, key)
    if st is None:
        st = SwarmState(key=key, value_json={})
        session.add(st)
    st.value_json = json.loads(json.dumps(value))          # a new object: the JSON column sees the change
    st.updated_at = utcnow()
    session.flush()


def ledger(session: Session) -> dict[str, Any]:
    led = _get(session, LEDGER_KEY)
    led.setdefault("spent", 0.0)
    led.setdefault("reserved", 0.0)
    led.setdefault("batches", {})
    jobs = led.setdefault("jobs", {})
    for j in JOBS:
        jobs.setdefault(j, {"spent": 0.0, "reserved": 0.0, "submitted": 0, "done": 0, "rejected": 0, "errors": 0})
    return led


def api_key(session: Session | None = None) -> str | None:
    env = (os.environ.get("ANTHROPIC_API_KEY") or "").strip()
    if env:
        return env
    if session is None:
        return None
    return (_get(session, KEY_KEY).get("key") or "").strip() or None


def set_key(session: Session, key: str | None) -> None:
    """A key from a sealed note (never logged); an empty value removes it."""
    key = (key or "").strip()
    if key and not key.startswith("sk-ant-"):
        raise ValueError("not an Anthropic key")
    _put(session, KEY_KEY, {"key": key, "set_at": utcnow().isoformat(timespec="seconds")} if key else {})


def until() -> date | None:
    v = cfg().get("until")
    try:
        return date.fromisoformat(str(v)) if v else None
    except ValueError:
        return None


def enabled(session: Session, today: date | None = None) -> str | None:
    """None when the burner may run, else why not (a short code for the public log)."""
    today = today or date.today()
    if not cfg().get("enabled", False):
        return "off"
    end = until()
    if end and today > end:
        if _get(session, KEY_KEY).get("key"):
            set_key(session, None)                        # the credits are gone: the stored key goes too
        return "past_until"
    if not api_key(session):
        return "no_key"
    return None


# -- money ------------------------------------------------------------------------------------------------------------
def usage_cost(usage: Any, m: str | None = None) -> float:
    p = prices(m)

    def g(name: str) -> int:
        v = getattr(usage, name, None) if not isinstance(usage, dict) else usage.get(name)
        return int(v or 0)
    return round((g("input_tokens") * p["input"] + g("cache_creation_input_tokens") * p["cache_write"]
                  + g("cache_read_input_tokens") * p["cache_read"] + g("output_tokens") * p["output"]) / 1e6, 6)


def reserve_for(chars: int, max_tokens: int, m: str | None = None) -> float:
    """The worst case of one request: its input (system + schema + user text at 1 token per 1.5 characters + 500;
    the live probe of 2026-11-15 measured 1.6 characters a token on comp tables and ~2 on prose) at the cache-write
    rate, and all of max_tokens at the output rate."""
    p = prices(m)
    return round(((chars / 1.5 + 500) * p["cache_write"] + max_tokens * p["output"]) / 1e6, 6)


def budget() -> float:
    return float(cfg().get("budget_usd", 90.0))


def room(led: dict[str, Any], job: str) -> float:
    """Dollars a new batch of `job` may reserve: inside both the job's share and the whole budget."""
    j = led["jobs"][job]
    job_left = float(job_cfg(job).get("budget_usd", 0)) - j["spent"] - j["reserved"]
    all_left = budget() - led["spent"] - led["reserved"]
    return max(0.0, min(job_left, all_left))


# -- the jobs ---------------------------------------------------------------------------------------------------------
@dataclass
class Job:
    key: str
    system: str
    schema: dict[str, Any]
    select: Callable[[Session, int, set[str]], list[tuple[str, str]]]    # -> [(item key, user text)]
    apply: Callable[[Session, str, dict[str, Any]], str]                  # -> "done" / "rejected: why"


_REGISTRY: dict[str, Job] = {}


def register(job: Job) -> Job:
    _REGISTRY[job.key] = job
    return job


def registry() -> dict[str, Job]:
    if not _REGISTRY:
        from engine import ai_jobs  # noqa: F401 - registers the four jobs
    return _REGISTRY


def request_params(job: Job, text: str) -> dict[str, Any]:
    jc = job_cfg(job.key)
    return {"model": model(), "max_tokens": int(jc.get("max_tokens", 1500)),
            "system": [{"type": "text", "text": job.system, "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": text}],
            "output_config": {"effort": str(jc.get("effort", "low")),
                              "format": {"type": "json_schema", "schema": job.schema}}}


def in_flight_keys(led: dict[str, Any], job: str) -> set[str]:
    out: set[str] = set()
    for b in led["batches"].values():
        if b.get("job") == job:
            out |= set((b.get("items") or {}).values())
    return out


def _text_of(message: Any) -> str:
    for block in getattr(message, "content", None) or []:
        if getattr(block, "type", None) == "text":
            return str(getattr(block, "text", "") or "")
    return ""


def ingest(session: Session, client: Any, batch_id: str, led: dict[str, Any]) -> dict[str, int]:
    """Book an ended batch: each result's real usage, its data through the job's apply(), then release the reservation."""
    b = led["batches"][batch_id]
    job = registry()[b["job"]]
    items: dict[str, str] = b.get("items") or {}
    counts = {"done": 0, "rejected": 0, "errors": 0}
    cost = 0.0
    failed: list[str] = []
    for res in client.messages.batches.results(batch_id):
        r = res.result
        kind = getattr(r, "type", None)
        key = items.get(res.custom_id)
        if kind != "succeeded":
            counts["errors"] += 1
            if key and kind != "canceled":                # an expired / canceled request was never answered
                failed.append(key)
            continue
        msg = r.message
        cost += usage_cost(getattr(msg, "usage", None) or {}, getattr(msg, "model", None) or model())
        if getattr(msg, "stop_reason", None) in ("max_tokens", "refusal") or key is None:
            counts["errors"] += 1
            if key:
                failed.append(key)
            continue
        try:
            data = json.loads(_text_of(msg))
            outcome = job.apply(session, key, data)
        except Exception as exc:                          # noqa: BLE001 - one bad answer never stops the rest
            log.warning("ai_batch %s %s: %s", b["job"], res.custom_id, type(exc).__name__)
            counts["errors"] += 1
            failed.append(key)
            continue
        counts["done" if outcome == "done" else "rejected"] += 1
        if outcome != "done":
            failed.append(key)
    if failed:
        tried = _get(session, TRIED_KEY)
        mine = tried.setdefault(b["job"], {})
        for k in failed:
            mine[k] = int(mine.get(k) or 0) + 1
        _put(session, TRIED_KEY, tried)
    j = led["jobs"][b["job"]]
    reserved = float(b.get("reserved") or 0)
    led["reserved"] = round(max(0.0, led["reserved"] - reserved), 6)
    j["reserved"] = round(max(0.0, j["reserved"] - reserved), 6)
    led["spent"] = round(led["spent"] + cost, 6)
    j["spent"] = round(j["spent"] + cost, 6)
    for k, v in counts.items():
        j[k] = j.get(k, 0) + v
    del led["batches"][batch_id]
    return counts


def submit(session: Session, client: Any, job_key: str, led: dict[str, Any]) -> int:
    """One new batch of `job_key` inside its reservation room; returns the requests sent (0 = nothing to do / no room)."""
    job = registry()[job_key]
    jc = job_cfg(job_key)
    chunk = int(jc.get("chunk", 300))
    max_tokens = int(jc.get("max_tokens", 1500))
    avail = room(led, job_key)
    if avail <= reserve_for(4000, max_tokens):
        return 0
    spent_tries = {k for k, n in (_get(session, TRIED_KEY).get(job_key) or {}).items() if int(n or 0) >= MAX_TRIES}
    picked = job.select(session, chunk, in_flight_keys(led, job_key) | spent_tries)
    requests, items, reserved = [], {}, 0.0
    for key, text in picked:
        r = reserve_for(len(job.system) + len(json.dumps(job.schema)) + len(text), max_tokens)
        if reserved + r > avail:
            break
        cid = f"{job_key}-{hashlib.sha1(key.encode()).hexdigest()[:20]}"
        requests.append({"custom_id": cid, "params": request_params(job, text)})
        items[cid] = key
        reserved += r
    if not requests:
        return 0
    batch = client.messages.batches.create(requests=requests)
    led["batches"][batch.id] = {"job": job_key, "n": len(requests), "reserved": round(reserved, 6),
                                "at": utcnow().isoformat(timespec="seconds"), "items": items}
    led["reserved"] = round(led["reserved"] + reserved, 6)
    led["jobs"][job_key]["reserved"] = round(led["jobs"][job_key]["reserved"] + reserved, 6)
    led["jobs"][job_key]["submitted"] += len(requests)
    return len(requests)


def make_client(session: Session) -> Any:
    import anthropic
    return anthropic.Anthropic(api_key=api_key(session), max_retries=3, timeout=120)


def tick(session: Session, *, client: Any = None, submit_new: bool = True, today: date | None = None) -> dict[str, Any]:
    """Poll every open batch (ingest the ended ones), then send at most one new batch per job that has room."""
    why = enabled(session, today)
    if why:
        return {"ai": why}
    client = client or make_client(session)
    led = ledger(session)
    out = {"ai_ingested": 0, "ai_submitted": 0, "ai_rejected": 0, "ai_errors": 0}
    for bid in list(led["batches"]):
        try:
            st = client.messages.batches.retrieve(bid)
        except Exception as exc:                          # noqa: BLE001 - try again next run
            log.warning("ai_batch retrieve %s: %s", bid, type(exc).__name__)
            continue
        if getattr(st, "processing_status", None) == "ended":
            c = ingest(session, client, bid, led)
            out["ai_ingested"] += c["done"]
            out["ai_rejected"] += c["rejected"]
            out["ai_errors"] += c["errors"]
            _put(session, LEDGER_KEY, led)
    if submit_new:
        # round robin: one batch per job per pass, passes until the in-flight limit, the money or the items run out
        limit = int(cfg().get("max_in_flight", 6))
        live = [j for j in JOBS if job_cfg(j).get("enabled", True)]
        while live and len(led["batches"]) < limit:
            for job_key in list(live):
                if len(led["batches"]) >= limit:
                    break
                try:
                    n = submit(session, client, job_key, led)
                except Exception as exc:                  # noqa: BLE001 - reported by name
                    out[f"ai_{job_key}_error"] = type(exc).__name__
                    n = 0
                _put(session, LEDGER_KEY, led)
                out["ai_submitted"] += n
                if not n:
                    live.remove(job_key)
    out.update(ai_spent=round(led["spent"], 2), ai_reserved=round(led["reserved"], 2), ai_in_flight=len(led["batches"]))
    return out


def status(session: Session) -> dict[str, Any]:
    led = ledger(session)
    return {"spent": round(led["spent"], 4), "reserved": round(led["reserved"], 4), "budget": budget(),
            "in_flight": len(led["batches"]), "jobs": led["jobs"], "key": bool(api_key(session)),
            "until": str(until()) if until() else None}


def job_summary(session: Session, *, left: bool = True) -> dict[str, Any]:
    """Counts only (the run log is public): per job $ spent / share, answers kept / rejected / errors, items still to do."""
    led = ledger(session)
    out: dict[str, Any] = {}
    for key in JOBS:
        j = led["jobs"].get(key) or {}
        row = {"spent": round(float(j.get("spent") or 0), 2), "share": float(job_cfg(key).get("budget_usd") or 0),
               "done": int(j.get("done") or 0), "rejected": int(j.get("rejected") or 0),
               "errors": int(j.get("errors") or 0)}
        if left:
            try:
                gone = {k for k, n in (_get(session, TRIED_KEY).get(key) or {}).items() if int(n or 0) >= MAX_TRIES}
                row["left"] = len(registry()[key].select(session, 100_000, in_flight_keys(led, key) | gone))
            except Exception as exc:                      # noqa: BLE001 - a count, never a stop
                row["left"] = type(exc).__name__
        out[key] = row
    return out


def burn(minutes: float = 60, poll_seconds: float = 60, *, client_factory: Callable[[Session], Any] | None = None,
         sleep: Callable[[float], None] = _time.sleep) -> dict[str, Any]:
    """Task `burn`: tick until the time is up or nothing is in flight and nothing more can be sent."""
    from db.database import session_scope
    deadline = _time.monotonic() + minutes * 60
    total = {"ai_ingested": 0, "ai_submitted": 0, "ai_rejected": 0, "ai_errors": 0}
    last: dict[str, Any] = {}
    while True:
        with session_scope() as s:
            last = tick(s, client=(client_factory or make_client)(s) if not enabled(s) else None)
        for k in total:
            total[k] += int(last.get(k) or 0)
        if last.get("ai") or (not last.get("ai_in_flight") and not last.get("ai_submitted")):
            break
        if _time.monotonic() + poll_seconds > deadline:
            break
        sleep(poll_seconds)
    with session_scope() as s:
        jobs = job_summary(s, left=not last.get("ai"))
    return {**last, **{f"{k}_total": v for k, v in total.items()}, "ai_jobs": jobs}


# -- small helpers the jobs share -----------------------------------------------------------------------------------
def number_in_text(n: int | float | None, text: str | None) -> bool:
    """The listing states this number (2,400 / 2400 / 2.4k are not guessed: only the digits as written)."""
    if not n or not text:
        return False
    n = int(n)
    forms = {f"{n:,}", str(n)}
    return any(re.search(rf"(?<![\d,.]){re.escape(f)}(?![\d])", text) for f in forms)


def desc_hash(text: str | None) -> str:
    return hashlib.sha1((text or "").encode()).hexdigest()[:16]


RANK_REFRESH_VALUED = 150     # this many new valuations since the ranking was made -> rank again (night valuation runs)


def ranked_leads(session: Session, today: date | None = None) -> list[int]:
    """Clone-ranked listed leads (eligible first, then the rest with a score), computed once a day and kept, and again
    once `RANK_REFRESH_VALUED` more houses have a valuation (a night valuation run prices hundreds of new listings)."""
    from sqlalchemy import func
    from db.models import Valuation
    today = today or date.today()
    cache = _get(session, RANK_KEY)
    valued = int(session.scalar(select(func.count(Valuation.id))) or 0)
    if cache.get("day") == today.isoformat() and cache.get("ids") \
            and valued - int(cache.get("valued") or 0) < RANK_REFRESH_VALUED:
        return [int(x) for x in cache["ids"]]
    from engine import lead_scoring as ls
    leads = ls.listed_leads(session)
    scored = []
    for ld in leads:
        try:
            s = ls.score(session, ld)
        except Exception:                                 # noqa: BLE001 - an odd record is skipped
            continue
        if s.eligible:
            scored.append((0, s.tier or 0, -s.score, ld.id))
        elif s.score > 0 and "retail" not in (s.why_not or "") and "off the market" not in (s.why_not or ""):
            scored.append((1, 9, -s.score, ld.id))
    ids = [x[3] for x in sorted(scored)]
    _put(session, RANK_KEY, {"day": today.isoformat(), "ids": ids, "valued": valued})
    return ids


def valued_leads(session: Session, today: date | None = None) -> list[int]:
    """The clone-ranked leads first, then every other lead whose house has a current valuation, best priority first
    (the operator 2026-11-15: the comp audit and the openers cover every valued lead once the ranked ones are done)."""
    from db.models import Lead, Valuation
    ranked = ranked_leads(session, today)
    seen = set(ranked)
    rest = session.scalars(select(Lead.id).join(Valuation, Valuation.property_id == Lead.property_id)
                           .where(Valuation.is_current.is_(True)).order_by(Lead.priority_rank_score.desc()))
    out = list(ranked)
    for lid in rest:
        if lid not in seen:
            seen.add(lid)
            out.append(lid)
    return out


def lead_scope(session: Session, job: str) -> list[int]:
    """The leads job B / C walk: every valued lead (`scope: all`) or only the clone-ranked ones, up to `limit`."""
    ids = valued_leads(session) if job_cfg(job).get("scope") == "all" else ranked_leads(session)
    return ids[: int(job_cfg(job).get("limit", 2000))]


def days_left(today: date | None = None) -> int | None:
    end = until()
    return (end - (today or date.today())).days if end else None

