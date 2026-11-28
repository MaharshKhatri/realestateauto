"""Direct Anthropic Messages API client: stdlib HTTPS only, a hard spend ledger, no SDK, no `claude auth login`.

It runs identically on the Mac and on a headless Linux VM because the only thing it needs is `ANTHROPIC_API_KEY` (environment, else the repo's git-ignored `.env`).

Spend control (the credits expire 2026-12-17 7:00 PM ET, so the ledger refuses every call after that moment):
  * every call RESERVES its worst case (all input tokens at the uncached rate + every `max_tokens` at the output rate) BEFORE it is made and is refused when the
    reservation would cross the daily cap, the group's daily cap or the sprint cap;
  * the real usage (`usage` in the response, cache reads / writes priced separately) replaces the reservation afterwards;
  * a call that fails in transit is booked at its reservation only when the request may have been processed (read timeout), else released.
The ledger is a JSON file (`data/brain/api_ledger.json`, git-ignored; `AI_LEDGER_PATH` overrides it, which is what the tests do), written atomically under an flock.

Request shape follows the current API for Sonnet 5.5 / Haiku 5.5 / Opus 5.5: no `temperature` / `top_p` / `top_k`, no prefill, no forced `tool_choice`, no `budget_tokens`; thinking is left on
adaptive and bounded with `output_config.effort`; JSON answers use `output_config.format` (structured outputs). A `refusal` stop reason is an error here: nothing is ever sent to anybody on it.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import random
import re
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"
ET = ZoneInfo("America/New_York")

HAIKU = "claude-haiku-5-5"
SONNET = "claude-sonnet-5-5"
OPUS = "claude-opus-5-5"

# USD per million tokens: (input, output, cache read, cache write 5 min). Source: the claude-api reference cached 2026-11-03 (Haiku 5.5 is $0.50 / $2.50 above 100K prompt tokens).
PRICES: dict[str, tuple[float, float, float, float]] = {
    HAIKU: (0.10, 0.50, 0.02, 0.125),
    SONNET: (2.00, 10.00, 0.10, 2.50),
    OPUS: (4.00, 20.00, 0.20, 5.00),
}
LONG_PROMPT_TOKENS = 100_000
HAIKU_LONG = (0.50, 2.50, 0.05, 0.625)

DAILY_CAP_USD = 4.50                                             # across every group, per Eastern calendar day
SPRINT_CAP_USD = 85.00                                           # the whole sprint (of $98.76 in expiring credit)
GROUP_DAILY_CAPS = {"negotiator": 2.75, "brain": 1.75}           # soft split of the daily cap so neither can starve the other
CREDITS_EXPIRE = datetime(2026, 12, 17, 19, 0, tzinfo=ET)        # the promotional credit ends here
CHARS_PER_TOKEN = 1.5                                            # measured 1.6 on comp tables; 1.5 reserves slightly more than needed


class ApiError(Exception):
    """The API (or the network) failed. `status` is the HTTP code (0 = transport), `retryable` tells a caller whether trying again later may help."""

    def __init__(self, message: str, *, status: int = 0, kind: str = "", retryable: bool = False) -> None:
        super().__init__(message)
        self.status, self.kind, self.retryable = status, kind, retryable


class BudgetExceeded(ApiError):
    pass


class NoKey(ApiError):
    pass


# -- key ---------------------------------------------------------------------------------------------------------------------------------
def env_path() -> Path:
    return Path(os.environ.get("WHOLESALING_ENV_FILE") or ROOT / ".env")


def api_key() -> str:
    key = (os.environ.get("ANTHROPIC_API_KEY") or "").strip()
    if key:
        return key
    with contextlib.suppress(OSError):
        for line in env_path().read_text(encoding="utf-8").splitlines():
            m = re.match(r"\s*(?:export\s+)?ANTHROPIC_API_KEY\s*=\s*(.*?)\s*$", line)
            if m:
                return m.group(1).strip().strip("'\"")
    return ""


def has_key() -> bool:
    return api_key().startswith("sk-ant-")


def redact(text: str) -> str:
    key = api_key()
    out = text.replace(key, "***") if key else text
    return re.sub(r"sk-ant-[A-Za-z0-9_-]{8,}", "sk-ant-***", out)


# -- ledger ------------------------------------------------------------------------------------------------------------------------------
def ledger_path() -> Path:
    return Path(os.environ.get("AI_LEDGER_PATH") or ROOT / "data" / "brain" / "api_ledger.json")


@contextlib.contextmanager
def _locked(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _read() -> dict[str, Any]:
    try:
        raw = json.loads(ledger_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    raw = raw if isinstance(raw, dict) else {}
    raw.setdefault("events", [])
    raw.setdefault("open", {})
    return raw


def _write(raw: dict[str, Any]) -> None:
    path = ledger_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(raw, indent=1), encoding="utf-8")
    os.replace(tmp, path)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)


def et_day(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(ET).strftime("%Y-%m-%d")


def spent(now: datetime | None = None, *, group: str | None = None) -> dict[str, float]:
    """{"day": ..., "sprint": ...} in USD, booked + still-reserved, optionally for one group."""
    raw = _read()
    today = et_day(now)
    day = total = 0.0
    for e in raw["events"]:
        if group and e.get("group") != group:
            continue
        total += float(e.get("cost") or 0)
        if e.get("day") == today:
            day += float(e.get("cost") or 0)
    for o in raw["open"].values():
        if group and o.get("group") != group:
            continue
        total += float(o.get("reserve") or 0)
        if o.get("day") == today:
            day += float(o.get("reserve") or 0)
    return {"day": round(day, 4), "sprint": round(total, 4)}


def price_for(model: str, prompt_tokens: int = 0) -> tuple[float, float, float, float]:
    if model == HAIKU and prompt_tokens > LONG_PROMPT_TOKENS:
        return HAIKU_LONG
    if model not in PRICES:
        raise ApiError(f"no price on file for {model}: refusing to spend blind", kind="no_price")
    return PRICES[model]


def worst_case(model: str, input_chars: int, max_tokens: int) -> float:
    est_in = int(input_chars / CHARS_PER_TOKEN) + 500
    p_in, p_out, _cr, cw = price_for(model, est_in)
    return round((est_in * max(p_in, cw) + max_tokens * p_out) / 1_000_000, 6)


def actual_cost(model: str, usage: dict[str, Any]) -> float:
    inp = int(usage.get("input_tokens") or 0)
    out = int(usage.get("output_tokens") or 0)
    cr = int(usage.get("cache_read_input_tokens") or 0)
    cw = int(usage.get("cache_creation_input_tokens") or 0)
    p_in, p_out, p_cr, p_cw = price_for(model, inp + cr + cw)
    return round((inp * p_in + out * p_out + cr * p_cr + cw * p_cw) / 1_000_000, 6)


def reserve(model: str, group: str, job: str, worst: float, now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    if now.astimezone(ET) >= CREDITS_EXPIRE:
        raise BudgetExceeded("the promotional credit expired 2026-12-17 7:00 PM ET: no further calls", kind="expired")
    with _locked(ledger_path()):
        raw = _read()
        # a reservation older than 20 minutes belongs to a crashed process: book it so a loop of crashes can never spend unseen
        for rid, o in list(raw["open"].items()):
            if now.timestamp() - float(o.get("at") or 0) > 1200:
                raw["events"].append({"ts": o.get("at"), "day": o.get("day"), "group": o.get("group"), "job": o.get("job"), "model": o.get("model"),
                                      "cost": o.get("reserve"), "note": "reservation expired (process died)"})
                raw["open"].pop(rid)
        _write(raw)
        tot = spent(now)
        grp = spent(now, group=group)
        if tot["sprint"] + worst > SPRINT_CAP_USD:
            raise BudgetExceeded(f"sprint cap ${SPRINT_CAP_USD:.2f} reached (${tot['sprint']:.2f} spent + ${worst:.3f} reserved)", kind="sprint_cap")
        if tot["day"] + worst > DAILY_CAP_USD:
            raise BudgetExceeded(f"daily cap ${DAILY_CAP_USD:.2f} reached (${tot['day']:.2f} so far today)", kind="daily_cap")
        gcap = GROUP_DAILY_CAPS.get(group)
        if gcap is not None and grp["day"] + worst > gcap:
            raise BudgetExceeded(f"{group} daily cap ${gcap:.2f} reached (${grp['day']:.2f} so far today)", kind="group_cap")
        rid = f"{int(now.timestamp() * 1000)}-{random.randrange(10**6):06d}"
        raw = _read()
        raw["open"][rid] = {"at": now.timestamp(), "day": et_day(now), "group": group, "job": job, "model": model, "reserve": worst}
        _write(raw)
        return rid


def settle(rid: str, cost: float | None, *, usage: dict[str, Any] | None = None, note: str = "") -> None:
    """Replace the reservation with the real cost (None = release without booking)."""
    with _locked(ledger_path()):
        raw = _read()
        o = raw["open"].pop(rid, None)
        if o is not None and cost is not None:
            raw["events"].append({"ts": o["at"], "day": o["day"], "group": o["group"], "job": o["job"], "model": o["model"], "cost": cost, **({"usage": usage} if usage else {}),
                                  **({"note": note} if note else {})})
        raw["events"] = raw["events"][-5000:]
        _write(raw)


def budget_report(now: datetime | None = None) -> dict[str, Any]:
    tot = spent(now)
    return {"today_usd": tot["day"], "daily_cap_usd": DAILY_CAP_USD, "sprint_usd": tot["sprint"], "sprint_cap_usd": SPRINT_CAP_USD,
            "groups_today": {g: spent(now, group=g)["day"] for g in GROUP_DAILY_CAPS}, "credit_expires_et": CREDITS_EXPIRE.isoformat()}


# -- transport ---------------------------------------------------------------------------------------------------------------------------
Transport = Callable[[str, dict[str, str], bytes, float], "tuple[int, dict[str, str], bytes]"]


def _ssl_context() -> ssl.SSLContext:
    with contextlib.suppress(Exception):
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    return ssl.create_default_context()


def https_transport(url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:           # noqa: S310 - fixed https URL
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, exc.read() or b""


@dataclass
class Result:
    text: str
    data: Any                                                    # parsed JSON when a schema was given
    stop_reason: str
    usage: dict[str, Any]
    cost: float
    model: str
    request_id: str = ""
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


def build_body(model: str, system: list[dict[str, Any]] | str, messages: list[dict[str, Any]], *, max_tokens: int, schema: dict[str, Any] | None = None,
               effort: str | None = None, tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"model": model, "max_tokens": int(max_tokens), "messages": messages}
    if system:
        body["system"] = [{"type": "text", "text": system}] if isinstance(system, str) else system
    out_cfg: dict[str, Any] = {}
    if effort:
        out_cfg["effort"] = effort
    if schema:
        out_cfg["format"] = {"type": "json_schema", "schema": schema}
    if out_cfg:
        body["output_config"] = out_cfg
    if tools:
        body["tools"] = tools
    return body


def cached(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}


def call(model: str, *, system: list[dict[str, Any]] | str, messages: list[dict[str, Any]], max_tokens: int, group: str, job: str, schema: dict[str, Any] | None = None,
         effort: str | None = None, tools: list[dict[str, Any]] | None = None, timeout: float = 120.0, transport: Transport | None = None, now: datetime | None = None,
         retries: int = 2, sleep: Callable[[float], None] = time.sleep) -> Result:
    """One Messages API call under the spend ledger. Raises ApiError / BudgetExceeded / NoKey; never returns a refusal or a truncated answer."""
    key = api_key()
    if not key.startswith("sk-ant-"):
        raise NoKey("no ANTHROPIC_API_KEY on this machine (add it to .env with scripts/set_anthropic_key.py)", kind="no_key")
    body = build_body(model, system, messages, max_tokens=max_tokens, schema=schema, effort=effort, tools=tools)
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    worst = worst_case(model, len(payload), max_tokens)
    rid = reserve(model, group, job, worst, now)
    headers = {"content-type": "application/json", "x-api-key": key, "anthropic-version": API_VERSION, "user-agent": "njw-desk/1.0"}
    send = transport or https_transport
    last: ApiError | None = None
    try:
        for attempt in range(retries + 1):
            try:
                status, hdrs, raw_bytes = send(API_URL, headers, payload, timeout)
            except (TimeoutError, OSError, urllib.error.URLError) as exc:
                # a read timeout may mean the request was processed: keep the reservation booked, the safe direction for a budget
                last = ApiError(f"network: {type(exc).__name__}", kind="network", retryable=True)
                if attempt < retries:
                    sleep(2.0 * (attempt + 1))
                    continue
                settle(rid, worst, note="transport failed after sending")
                rid = ""
                raise last from None
            if status in (429, 500, 502, 503, 504, 529) and attempt < retries:
                wait = float(hdrs.get("retry-after") or 0) or 3.0 * (attempt + 1)
                sleep(min(wait, 30.0))
                continue
            break
        text_raw = raw_bytes.decode("utf-8", "replace")
        try:
            data = json.loads(text_raw)
        except ValueError:
            settle(rid, None)
            rid = ""
            raise ApiError(f"HTTP {status}: unreadable response", status=status, kind="bad_json", retryable=status >= 500) from None
        if status != 200 or data.get("type") == "error":
            err = (data.get("error") or {}) if isinstance(data, dict) else {}
            settle(rid, None)
            rid = ""
            raise ApiError(f"HTTP {status} {err.get('type', '')}: {redact(str(err.get('message', ''))[:300])}", status=status, kind=str(err.get("type") or "http"),
                           retryable=status in (408, 409, 429) or status >= 500)
        usage = data.get("usage") or {}
        cost = actual_cost(model, usage)
        settle(rid, cost, usage={k: usage.get(k) for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")})
        rid = ""
        stop = str(data.get("stop_reason") or "")
        text = "".join(b.get("text", "") for b in data.get("content", []) if isinstance(b, dict) and b.get("type") == "text")
        if stop == "refusal":
            raise ApiError("the model declined this request (refusal): nothing is sent", kind="refusal")
        if stop == "max_tokens":
            raise ApiError("the answer was cut off at max_tokens: discarded", kind="truncated")
        parsed: Any = None
        if schema:
            try:
                parsed = json.loads(text)
            except ValueError:
                raise ApiError("the structured answer was not valid JSON: discarded", kind="bad_schema") from None
        return Result(text=text, data=parsed, stop_reason=stop, usage=usage, cost=cost, model=str(data.get("model") or model), request_id=hdrs.get("request-id", ""), raw=data)
    finally:
        if rid:
            settle(rid, None)


def ping(model: str = HAIKU, *, transport: Transport | None = None) -> dict[str, Any]:
    """The smallest real call (about $0.0001): proves the key, the model id and the request shape work from THIS machine."""
    res = call(model, system="Answer with one word.", messages=[{"role": "user", "content": "Say OK."}], max_tokens=64, group="negotiator", job="ping", effort="low", transport=transport)
    return {"ok": True, "model": res.model, "reply": res.text.strip()[:20], "cost_usd": res.cost, "request_id": res.request_id}
