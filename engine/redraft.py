"""v6.8: the AI redraft loop. A reply the gates refuse is written AGAIN by the model, told exactly why it was refused.

The operator (2026-12-10): "Why would an SMS ever be stuck? Everything that goes out should go through Claude, have an AI audit it, and always
have a natural response waiting." Before this, a refused draft fell straight to fixed templates (text_rules.fallback_texts, sms_safe rungs, the
e-mail _fallback) or to an [SMS-STUCK] alert / the approval queue.

Now, when a gate refuses a draft (self_audit, text_rules / walkthrough_policy, human_copy.lint and the greeting check, the conversation memory,
the state gate, repeat / duplicate checks, the buyer guard, the e-mail validators V1-V14), the caller hands its refusal reasons to `run()`:

    attempt 1  Haiku   "your previous draft was refused because: <reasons>; write a new one that fixes every reason and still answers their
    attempt 2  Haiku    latest message"  (the reasons of the attempt before it each time)
    attempt 3  Sonnet

Every redraft goes through the caller's SAME `check` (nothing bypasses a gate; numbers still come only from code: the caller's price checks refuse
any dollar figure the code didn't allow). Only when every attempt fails, or the budget / API / router says no, does the caller fall back to its
deterministic templates and then to [SMS-STUCK] / the approval queue.

Every outcome is recorded (telemetry.reply_outcomes: channel, source ai / ai_redraft / template / human / none, attempts, refusal reason CODES,
never text). `stuck_line()` is the digest header's stuck rate; `self_heal()` mails ONE [SELF-HEAL] a day naming every refusal class seen 3+
times in 24 hours (counts only), so the next code fix is obvious.

Calls go through engine.llm_router.call (job "redraft", the reply route; booked in the reply bucket of the AI budget), never ac.call.
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

from engine import anthropic_client as ac

LOGGER = logging.getLogger(__name__)
ENABLED = True                                   # tests written before v6.8's redraft pin it off (conftest `_pre_v68_defaults`)
JOB = ac.REDRAFT_JOB
DEFAULT_MODELS = ("haiku", "haiku", "sonnet")    # REDRAFT_MODELS="haiku,haiku,sonnet" overrides; an empty value turns the loop off
SELF_HEAL_MIN = 3                                # a refusal class seen this many times in 24 h gets named in the daily [SELF-HEAL]
STUCK_SOURCES = ("human", "none")                # nothing went out by itself


# -- reason codes ------------------------------------------------------------------------------------------------------------------------
_CODES: tuple[tuple[str, str], ...] = (
    (r"self-audit", "self_audit"),
    (r"repeat|same text|already went|duplicate", "repeat"),
    (r"in-person|meeting|attend", "in_person"),
    (r"booked walkthrough|booked|on the calendar", "booked_claim"),
    (r"live-walkthrough|walkthrough", "walkthrough"),
    (r"excuse", "excuse"),
    (r"greeting", "greeting"),
    (r"unanswered|ignores", "unanswered_question"),
    (r"re-asks|asks for a fact|answered question|already answered", "reask"),
    (r"unsupported claim or price|price|dollar|number", "price"),
    (r"300-character|segment|length", "length"),
    (r"three sentences|closing question", "sentences"),
    (r"closing action", "no_closing_action"),
    (r"boilerplate|prohibited|copy|lint|em-dash|markdown", "copy"),
    (r"licen[cs]e|local partner|my buyer|partners", "unverified_claim"),
    (r"buyer disclosure|buyer guard|protected listing|buyer_privacy", "buyer_guard"),
    (r"state gate|state_gate|blocked state|v8", "state_gate"),
    (r"conversation|ball is with them|unprompted|filler", "conversation"),
    (r"binding|access code", "binding"),
    (r"empty", "empty"),
    (r"budget", "budget"),
)


def reason_code(reason: str) -> str:
    """A short class for one refusal reason (counts and alerts use the class, never the text)."""
    text = str(reason or "").strip()
    m = re.match(r"^(V\d{1,2}|MEDIA_RECEIPT|BUYER_PRIVACY|GROUNDING)\b", text)
    if m:
        return "email_" + m.group(1).lower()
    low = text.lower()
    for pattern, code in _CODES:
        if re.search(pattern, low):
            return code
    words = re.findall(r"[a-z]+", low)[:3]
    return "_".join(words) or "unknown"


def codes(reasons: Iterable[str]) -> list[str]:
    return sorted({reason_code(r) for r in reasons if str(r or "").strip()})


# -- the loop ----------------------------------------------------------------------------------------------------------------------------
@dataclass
class Outcome:
    text: Any = None                             # the accepted redraft (whatever `attempt` returned), or None
    attempts: int = 0
    reasons: list[str] = field(default_factory=list)   # every refusal reason seen (the first draft's included)
    error: str = ""                              # budget / api / disabled: why the loop stopped early

    @property
    def ok(self) -> bool:
        return self.text is not None


def models() -> tuple[str, ...]:
    raw = os.environ.get("REDRAFT_MODELS")
    names = DEFAULT_MODELS if raw is None else tuple(n.strip().lower() for n in raw.split(",") if n.strip())
    ids = {"haiku": ac.HAIKU, "sonnet": ac.SONNET}
    return tuple(ids.get(n, n) for n in names)


def enabled(now: datetime | None = None) -> bool:
    if not ENABLED or not models():
        return False
    try:
        return bool(ac.api_key()) and ac.ai_window(now)
    except Exception:                                                # noqa: BLE001 - can't tell = no redraft (the templates follow)
        return False


MIN_TEXT_TOKENS = 1500    # v7.2 (Dec 11 [SELF-HEAL]: redraft_api_truncated x18): adaptive thinking shares max_tokens with the answer, so a
MIN_SCHEMA_TOKENS = 2400  # 400-1200 cap discarded paid drafts; every redraft call gets at least these, and asks for low effort
REDRAFT_EFFORT = "low"
MAX_TRUNCATIONS = 2       # v7.2: two cut-off drafts in one loop end it (the third model would be cut off too, and Sonnet costs 5x)
TRUNCATION_RETRY = True   # v6.8 (Dec 10, Gipsy: "redraft api:truncated" ended the loop): a cut-off draft moves to the next model


def feedback(reasons: Iterable[str]) -> str:
    rows = [str(r).strip() for r in reasons if str(r or "").strip()]
    listed = "; ".join(f"({i}) {r}" for i, r in enumerate(dict.fromkeys(rows), 1)) or "(1) it did not pass the send checks"
    return ("Your previous draft was refused because: " + listed + ". Write a new one that fixes every reason and still answers "
            "their latest message. Never add a dollar figure the briefing does not give you, never claim a meeting, a booked walkthrough, "
            "funds, a license or a partner that is not on record, and never repeat a sentence already sent."
            + (" Do NOT ask for photos, pictures or a video: the listing already shows them. Ask what the listing can't answer "
               "(vacant or occupied, the seller's timeline, the seller's net, roof / furnace / water-heater ages)."
               if any("photo" in r.lower() or "video" in r.lower() for r in rows) else ""))


def run(*, first_reasons: Iterable[str], attempt: Callable[[str, str, int], Any], check: Callable[[Any], Iterable[str]],
        now: datetime | None = None, model_ids: tuple[str, ...] | None = None) -> Outcome:
    """Redraft up to len(models) times. `attempt(model_id, feedback_text, index)` returns a candidate (None / "" = empty); `check(candidate)`
    returns the refusal reasons (empty = it passes every gate). Never raises: a budget / API / router failure ends the loop."""
    out = Outcome(reasons=[str(r) for r in first_reasons if str(r or "").strip()])
    if not enabled(now):
        out.error = "disabled"
        return out
    last = list(out.reasons)
    cut = 0
    for i, model in enumerate(model_ids or models()):
        out.attempts = i + 1
        try:
            cand = attempt(model, feedback(last), i)
        except ac.BudgetExceeded as exc:
            out.error = "budget:" + str(getattr(exc, "kind", "") or "cap")
            break
        except (ac.ApiError, OSError, ValueError, KeyError, TypeError) as exc:
            out.error = "api:" + str(getattr(exc, "kind", "") or type(exc).__name__)
            if TRUNCATION_RETRY and getattr(exc, "kind", "") in ("truncated", "max_tokens"):
                cut += 1
                if cut >= MAX_TRUNCATIONS:
                    break
                last = list(last) + ["the reply was cut off: write it in 1 to 3 short sentences"]   # v6.8: try the next model
                continue
            break
        try:
            why = ["empty draft"] if cand is None or (isinstance(cand, str) and not cand.strip()) else [str(w) for w in check(cand) if w]
        except Exception as exc:                                     # noqa: BLE001 - a check that crashes refuses (fail closed)
            why = [f"check error {type(exc).__name__}"]
        if not why:
            out.text = cand
            return out
        LOGGER.info("redraft %d (%s) refused: %s", i + 1, model, "; ".join(why)[:200])
        last = why
        out.reasons += why
    return out


def call(*, system: Any, user: str, model: str, group: str, now: datetime | None = None, max_tokens: int = 600,
         schema: dict[str, Any] | None = None, timeout: float = 20.0, data_class: Any = None, transport: Any = None) -> Any:
    """One redraft request through the router (Claude only: the payload carries a person's messages / our numbers)."""
    from engine import llm_router
    kw: dict[str, Any] = {"data_class": data_class} if data_class is not None else {}
    if transport is not None:
        kw["transport"] = transport
    if REDRAFT_EFFORT:
        kw["effort"] = REDRAFT_EFFORT
    max_tokens = max(int(max_tokens or 0), MIN_SCHEMA_TOKENS if schema is not None else MIN_TEXT_TOKENS)
    return llm_router.call(job=JOB, group=group, system=system, messages=[{"role": "user", "content": user}], max_tokens=max_tokens,
                           schema=schema, timeout=timeout, retries=0, now=now, allow_provider_fallbacks=False, force_provider="anthropic",
                           force_model=model, validate=schema is None, **kw)


# -- outcomes, stuck rate, self-heal -----------------------------------------------------------------------------------------------------
def record(channel: str, source: str, *, attempts: int = 0, reasons: Iterable[str] = (), deal_id: Any = None, key: str = "",
           now: datetime | None = None) -> None:
    """One reply outcome (codes only). Never raises."""
    try:
        from engine import telemetry
        telemetry.record_reply_outcome(channel, source, attempts=attempts, reasons=codes(reasons), deal_id=deal_id, event_ts=now,
                                       dedupe=f"reply:{channel}:{key}" if key else None)
    except Exception:                                                # noqa: BLE001
        LOGGER.debug("reply outcome not recorded", exc_info=True)


def stats(now: datetime | None = None, hours: int = 24) -> dict[str, Any]:
    from engine import telemetry
    now = now or datetime.now(timezone.utc)
    rows = telemetry.final_outcomes(telemetry.reply_outcomes_since(now - timedelta(hours=hours)))   # v7.3: one row per message
    by_source: dict[str, int] = {}
    classes: dict[str, int] = {}
    for r in rows:
        by_source[r["source"]] = by_source.get(r["source"], 0) + 1
        for c in filter(None, str(r.get("reasons") or "").split(",")):
            classes[c] = classes.get(c, 0) + 1
    total = len(rows)
    stuck = sum(by_source.get(s, 0) for s in STUCK_SOURCES)
    return {"total": total, "stuck": stuck, "rate": round(100.0 * stuck / total, 1) if total else 0.0, "by_source": by_source,
            "classes": classes}


def stuck_line(now: datetime | None = None) -> str:
    s = stats(now)
    if not s["total"]:
        return "REPLY STUCK RATE (24 h): no replies recorded yet"
    parts = ", ".join(f"{k} {s['by_source'].get(k, 0)}" for k in ("ai", "ai_redraft", "template", "human", "none"))
    return f"REPLY STUCK RATE (24 h): {s['rate']}% ({s['stuck']} of {s['total']} answered by nobody automatically; {parts})"


def _self_heal_path():
    from engine import desk_state
    return desk_state.directory() / "self_heal.json"


def self_heal(now: datetime | None = None, *, emit: Callable[..., Any] | None = None) -> int:
    """ONE [SELF-HEAL] e-mail a day (Eastern) naming every refusal class seen SELF_HEAL_MIN+ times in 24 h, with counts only. -> classes named."""
    from zoneinfo import ZoneInfo
    now = now or datetime.now(timezone.utc)
    day = now.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    path = _self_heal_path()
    try:
        done = json.loads(path.read_text())
    except (OSError, ValueError):
        done = {}
    if done.get("day") == day:
        return 0
    recurring = sorted(((c, n) for c, n in stats(now)["classes"].items() if n >= SELF_HEAL_MIN), key=lambda x: (-x[1], x[0]))
    if not recurring:
        return 0
    body = ["Refusal classes that blocked reply drafts 3+ times in the last 24 hours (counts only).",
            "Each is a gate the AI keeps tripping: fix the prompt or the rule so drafts stop being refused.", ""]
    body += [f"- {c}: {n}" for c, n in recurring]
    body += ["", stuck_line(now)]
    if emit is None:
        from engine import desk_alerts
        emit = desk_alerts.emit
    emit("SELF-HEAL", f"self-heal {day}", "\n".join(body))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"day": day, "classes": dict(recurring)}))
    tmp.replace(path)
    return len(recurring)


__all__ = ["run", "call", "record", "stats", "stuck_line", "self_heal", "reason_code", "codes", "feedback", "Outcome", "enabled", "models"]
