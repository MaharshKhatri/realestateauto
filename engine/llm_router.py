"""v6.4: the one LLM router. Every model call in the engine goes through `call()` (a test enforces it: `ac.call(` appears only here).

It picks a provider per JOB and per how sensitive the PAYLOAD is, falls back cleanly, books every call in the one spend ledger
(data/brain/api_ledger.json, free tiers at $0.00 with provider + model) and keeps the desk inside the Claude Max API credit (engine/anthropic_client's
billing-cycle budget). A model's text gets exactly the same downstream checks whichever provider wrote it: the callers' gates (no dollar figure the
code didn't add, offer_ladder.self_audit, human_copy.lint incl. attendance and live-walkthrough wording, send_state_gate, the buyer guard) run on the
returned text, never on the provider.

DATA CLASSES (decided by code, never by a model; when unsure, the stricter class):
  PUBLIC   listing text, public comps, open-data records, our own counts; no person's name, e-mail, phone or private message
  CONTACT  anything with a seller's, agent's or buyer's name, e-mail, phone or their message text (and photos a person sent)
  DEAL     our numbers: ARV, ceiling, buyer max, fee, opening / walk-away
Providers by class:
  anthropic    PUBLIC, CONTACT, DEAL (Claude API; the Max credit)
  gemini_paid  PUBLIC, CONTACT (paid Gemini does not train on prompts); never DEAL; OFF unless LLM_GEMINI_PAID=on
  gemini_free  PUBLIC ONLY, redacted again before it leaves: the free tier's terms say not to send personal or confidential data and that free-tier
               prompts are used to improve Google's products ("Used to improve our products: Yes", aistudio.google.com/docs/pricing, read 2026-12-10)
  groq         PUBLIC ONLY, redacted (turn on Zero Data Retention in the Groq console, Data Controls)
  template     engine/reply_templates.py, $0, always available
Not used: DeepSeek (hosted in China), Cerebras (no permanent free tier), OpenRouter free models (some upstreams train on prompts), self-hosted models
on the ARM VM (a few tokens a second), a subscription OAuth sign-in (the Consumer Terms forbid it inside another product).

A non-Anthropic provider may write a seller / agent / buyer reply only when it is in LLM_REPLY_PROVIDERS (default "anthropic") AND, for gemini_paid,
its newest golden replay (scripts/replay_golden.py --provider gemini_paid) passes at least as many cases as Haiku's with zero gate failures.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timezone
from enum import IntEnum
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from engine import anthropic_client as ac  # noqa: E402

LOGGER = logging.getLogger(__name__)
SPEND_ALERT = True                                               # tests written before v6.3 pin this off (conftest)
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GEMINI_MODEL_DEFAULT = "gemini-3.8-flash"                       # the newest Flash on aistudio.google.com/docs/pricing (read 2026-12-10)
GROQ_MODEL_DEFAULT = "openai/gpt-oss-120b"                      # console.groq.com/docs/rate-limits (read 2026-12-10)
# Paid Gemini 3.8 Flash, USD per MTok (input, output): $0.75 / $3.75 through 2026-12-31, $1.50 / $7.50 from 2027-01-01 (aistudio.google.com/docs/pricing).
GEMINI_PAID_PRICES = ((date(2027, 1, 1), (0.75, 3.75)), (date(9999, 1, 1), (1.50, 7.50)))
# Free-tier request limits. Groq's page gives 30 RPM / 1,000 RPD for gpt-oss-120b (labelled the Developer plan's base limits); Google's page lists no
# free RPD for Flash, so 250 is a conservative default. Override with GEMINI_FREE_RPD / GROQ_FREE_RPD; the router stops at 85%.
GEMINI_FREE_RPD_DEFAULT = 250
GROQ_FREE_RPD_DEFAULT = 1000
QUOTA_STOP = 0.85
BREAKER_FAILS = 3
BREAKER_SECONDS = 15 * 60
GOLDEN_DIR = ROOT / "data" / "brain"
FORCE: tuple[str, str] | None = None                             # scripts/replay_golden.py --provider X --model Y: every call goes to X
# Lean context (v6.3 STEP 0B.3): replies 400 output tokens, classification 200, digests 900; the thread = the last 3 messages plus deal facts.
REPLY_MAX_TOKENS, CLASSIFY_MAX_TOKENS, DIGEST_MAX_TOKENS = 700, 200, 900
REPLY_MIN_TOKENS = 700   # v7.3: a reply / text draft never gets under 700 (adaptive thinking shares the cap; 400-500 cut drafts off)
LEAN_HISTORY = 3


def lean() -> bool:
    return ac.model_policy() == "lean"


def tokens(kind: str, legacy: int) -> int:
    """The output cap for a call: the lean cap under the lean policy (never above the caller's own), else the caller's."""
    cap = legacy if not lean() else min(legacy, {"reply": REPLY_MAX_TOKENS, "classify": CLASSIFY_MAX_TOKENS,
                                                   "digest": DIGEST_MAX_TOKENS}.get(kind, legacy))
    return max(cap, REPLY_MIN_TOKENS) if kind == "reply" else cap


def history_window(history: list[Any], legacy: int) -> list[Any]:
    return list(history)[-(LEAN_HISTORY if lean() else legacy):]


def system_block(text: str) -> Any:
    """One cached system block per brain (5-minute TTL) under the lean policy; the plain string otherwise."""
    return [ac.cached(text)] if lean() else text


class DataClass(IntEnum):
    PUBLIC = 0
    CONTACT = 1
    DEAL = 2


class DataClassRefused(ac.ApiError):
    """A payload of this data class may not go to this provider: raised BEFORE any network I/O."""


# -- data classes --------------------------------------------------------------------------------------------------------------------------
_EMAIL = re.compile(r"[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63})+")
_PHONE = re.compile(r"(?<!\d)(?:\+?1[\s.\-]?)?\(?\d{3}\)?[\s.\-]?\d{3}[\s.\-]?\d{4}(?!\d)")
_URL_QUERY = re.compile(r"https?://[^\s\"'<>]*\?[^\s\"'<>]*")
_MESSAGE_BLOCK = re.compile(r'(?i)<untrusted_data source="[^"]*(?:reply|thread|message|sms|e-?mail|inbound|seller|subject|document|briefing|conversation|text)[^"]*">')
_DEAL_FIELD = re.compile(r'(?i)"(?:ceiling|buyer_max|buyer max|walk_?away|mao(?:_\w+)?|fee|target_fee|assignment_fee|opening(?:_offer)?|anchor_offer|arv|'
                         r'max_offer|operator_max_offer|operator_ceiling|cash_buyer_max|net_spread|spread|rehab|est_rehab)"\s*:'
                         r"|\b(?:BUYER_MAX|CEILING|WALK_?AWAY|OUR_FEE|OPENING_OFFER)\b")
_NAME_FIELD = re.compile(r'(?i)"(?:name|first|first_name|last_name|agent(?:_name)?|seller(?:_name)?|buyer(?:_name)?|owner(?:_name)?|contact|from|sender(?:_name)?|signer)"\s*:\s*"([^"]{2,80})"')


def _flatten(system: Any, messages: Any) -> tuple[str, bool]:
    """All text of a request, and whether it carries an image / document block."""
    media = False
    parts: list[str] = []

    def walk(o: Any) -> None:
        nonlocal media
        if isinstance(o, str):
            parts.append(o)
        elif isinstance(o, dict):
            if o.get("type") in ("image", "document"):
                media = True
                return
            for k, v in o.items():
                if k in ("cache_control", "type", "role"):
                    continue
                walk(v)
        elif isinstance(o, (list, tuple)):
            for v in o:
                walk(v)
    walk(system)
    walk(messages)
    return "\n".join(parts), media


def classify_payload(system: Any, messages: Any, *, known_names: tuple[str, ...] | list[str] = ()) -> DataClass:
    """CONTACT for an e-mail address, a phone number, a message block, a person-name field, a known contact name or a media block a person sent;
    DEAL for our numbers (ceiling, buyer_max, fee ...); PUBLIC otherwise. Both CONTACT and DEAL -> DEAL (the stricter)."""
    text, media = _flatten(system, messages)
    deal = bool(_DEAL_FIELD.search(text))
    contact = bool(media or _EMAIL.search(text) or _PHONE.search(text) or _MESSAGE_BLOCK.search(text) or _NAME_FIELD.search(text))
    if not contact:
        low = text.lower()
        contact = any(n and len(n.strip()) >= 3 and n.strip().lower() in low for n in known_names)
    if deal:
        return DataClass.DEAL
    return DataClass.CONTACT if contact else DataClass.PUBLIC


def redact_public(text: str) -> str:
    """Strip e-mails, phones, URLs with query strings and person-name fields (and an API key, if one ever slipped in) from a PUBLIC payload."""
    out = ac.redact(str(text or ""))
    out = _URL_QUERY.sub("<url>", out)
    out = _EMAIL.sub("<email>", out)
    out = _PHONE.sub("<phone>", out)
    out = _NAME_FIELD.sub(lambda m: m.group(0).replace(m.group(1), "<name>"), out)
    return out


# -- schema validation (every provider's JSON is checked in code; invalid = an error, never a result) -------------------------------------
def schema_problems(value: Any, schema: dict[str, Any] | None, path: str = "$") -> list[str]:
    if not schema:
        return []
    out: list[str] = []
    t = schema.get("type")
    types = t if isinstance(t, list) else [t] if t else []
    checks = {"object": lambda v: isinstance(v, dict), "array": lambda v: isinstance(v, list), "string": lambda v: isinstance(v, str),
              "boolean": lambda v: isinstance(v, bool), "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
              "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool), "null": lambda v: v is None}
    if types and not any(checks.get(x, lambda v: True)(value) for x in types):
        return [f"{path}: expected {'/'.join(map(str, types))}"]
    if "enum" in schema and value not in schema["enum"]:
        out.append(f"{path}: not one of the allowed values")
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        for k in schema.get("required") or []:
            if k not in value:
                out.append(f"{path}.{k}: missing")
        if schema.get("additionalProperties") is False:
            out += [f"{path}.{k}: not allowed" for k in value if k not in props]
        for k, v in value.items():
            if k in props:
                out += schema_problems(v, props[k], f"{path}.{k}")
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, v in enumerate(value):
            out += schema_problems(v, schema["items"], f"{path}[{i}]")
    return out


def _check(provider: str, schema: dict[str, Any] | None, validate: bool) -> dict[str, Any] | None:
    """The schema the router checks for this provider. Claude answers through structured outputs (output_config.format) and every Claude caller
    keeps the checks it had before the router (the negotiator's V1, triage's grounding, the MI underwriter's range check), so the router checks
    the other providers' JSON only: Gemini and Groq are not schema-constrained the same way."""
    return schema if validate and provider != "anthropic" else None


def _validated(res: ac.Result, schema: dict[str, Any] | None) -> ac.Result:
    if schema:
        bad = schema_problems(res.data, schema)
        if bad:
            raise ac.ApiError("the structured answer did not match the schema: discarded (" + "; ".join(bad[:3]) + ")", kind="bad_schema")
    return res


# -- ledger flags: breaker, free-tier quota, once-a-day alerts (shared across processes) ----------------------------------------------------
_BREAK: dict[str, list[float]] = {}                              # provider -> [consecutive fails, skip-until epoch] (this process)


def _flags_edit(fn: Callable[[dict[str, Any]], Any]) -> Any:
    with ac._locked(ac.ledger_path()):
        raw = ac._read()
        out = fn(raw)
        ac._write(raw)
        return out


def _flags() -> dict[str, Any]:
    try:
        return ac._read()
    except ac.BudgetExceeded:
        return {}


def breaker_open(provider: str, now: datetime) -> bool:
    t = now.timestamp()
    mine = _BREAK.get(provider)
    if mine and mine[1] > t:
        return True
    shared = ((_flags().get("llm_breakers") or {}).get(provider) or {})
    return float(shared.get("until") or 0) > t


def note_failure(provider: str, now: datetime) -> None:
    cell = _BREAK.setdefault(provider, [0, 0.0])
    cell[0] += 1
    if cell[0] >= BREAKER_FAILS:
        cell[1] = now.timestamp() + BREAKER_SECONDS
        cell[0] = 0
        with contextlib.suppress(Exception):
            _flags_edit(lambda raw: raw.setdefault("llm_breakers", {}).__setitem__(provider, {"until": cell[1], "set": now.timestamp()}))


def transport_failure(exc: ac.ApiError) -> bool:
    """What counts toward the breaker: the provider itself failing (network, timeout, HTTP 429 / 5xx / other HTTP errors). A schema miss, a
    truncated or refused answer is the request's problem, not the provider's: the next step is tried, the breaker is not touched."""
    return bool(exc.retryable) or int(exc.status or 0) >= 400 or (exc.kind or "") in ("network", "timeout", "http", "rate_limited", "overloaded", "error")


def note_success(provider: str) -> None:
    _BREAK.pop(provider, None)


def free_rpd(provider: str) -> int:
    name, default = {"gemini_free": ("GEMINI_FREE_RPD", GEMINI_FREE_RPD_DEFAULT), "groq": ("GROQ_FREE_RPD", GROQ_FREE_RPD_DEFAULT)}.get(provider, ("", 0))
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default


def quota_used(provider: str, now: datetime) -> int:
    return int((((_flags().get("llm_quota") or {}).get(provider) or {}).get(ac.et_day(now)) or 0))


def quota_ok(provider: str, now: datetime) -> bool:
    limit = free_rpd(provider)
    return not limit or quota_used(provider, now) < limit * QUOTA_STOP


def note_request(provider: str, now: datetime) -> None:
    day = ac.et_day(now)

    def bump(raw: dict[str, Any]) -> None:
        cell = raw.setdefault("llm_quota", {}).setdefault(provider, {})
        for d in [d for d in cell if d != day]:
            cell.pop(d)
        cell[day] = int(cell.get(day) or 0) + 1
    with contextlib.suppress(Exception):
        _flags_edit(bump)


# -- providers ---------------------------------------------------------------------------------------------------------------------------
@dataclass
class Request:
    job: str
    group: str
    system: Any
    messages: list[dict[str, Any]]
    max_tokens: int
    schema: dict[str, Any] | None = None
    effort: str | None = None
    tools: list[dict[str, Any]] | None = None
    timeout: float = 120.0
    now: datetime | None = None
    retries: int = 2
    allow_provider_fallbacks: bool = True
    data_class: DataClass = DataClass.CONTACT


HttpPost = Callable[[str, dict[str, str], bytes, float], "tuple[int, dict[str, str], bytes]"]


USER_AGENT = "khatri-acquisitions-desk/1.0"   # 2026-12-11: Groq's edge answers urllib's default "Python-urllib/3.x" with HTTP 403


def http_post(url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[int, dict[str, str], bytes]:
    headers = {"User-Agent": USER_AGENT, **headers}
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ac._ssl_context()) as resp:     # noqa: S310 - fixed https URLs
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, exc.read() or b""


def _env_key(name: str) -> str:
    """A provider key: the process env, the repo's .env, then the service env file (v7.3: units that load only the service file found none)."""
    return ac.env_setting(name)


def _on(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in ("1", "on", "true", "yes")


class Anthropic:
    name = "anthropic"
    allowed = frozenset({DataClass.PUBLIC, DataClass.CONTACT, DataClass.DEAL})

    def configured(self) -> bool:
        return bool(ac.api_key())                                    # the same test the callers made before the router (ac.call itself refuses no key)

    def call(self, req: Request, model: str, transport: Any = None) -> ac.Result:
        kw: dict[str, Any] = {"transport": transport} if transport else {}
        res = ac.call(model, system=req.system, messages=req.messages, max_tokens=req.max_tokens, group=req.group, job=req.job, schema=req.schema,
                      effort=req.effort, tools=req.tools, timeout=req.timeout, now=req.now, retries=req.retries,
                      allow_provider_fallbacks=req.allow_provider_fallbacks, **kw)
        return res


def _text_payload(req: Request, *, redact: bool) -> tuple[str, str]:
    sys_text, _ = _flatten(req.system, [])
    user_text, _ = _flatten([], req.messages)
    if redact:
        sys_text, user_text = redact_public(sys_text), redact_public(user_text)
    return sys_text, user_text


def _strip_for_gemini(schema: Any) -> Any:
    """Gemini's responseSchema takes an OpenAPI subset: drop additionalProperties (the code validates it afterwards)."""
    if isinstance(schema, dict):
        return {k: _strip_for_gemini(v) for k, v in schema.items() if k not in ("additionalProperties", "$schema")}
    if isinstance(schema, list):
        return [_strip_for_gemini(v) for v in schema]
    return schema


def _parse_json(text: str, schema: dict[str, Any] | None) -> Any:
    if not schema:
        return None
    try:
        return json.loads(text)
    except ValueError:
        m = re.search(r"\{.*\}", text or "", re.S)
        if m:
            with contextlib.suppress(ValueError):
                return json.loads(m.group(0))
        raise ac.ApiError("the structured answer was not valid JSON: discarded", kind="bad_schema") from None


def gemini_paid_price(now: datetime) -> tuple[float, float]:
    d = now.astimezone(ac.ET).date()
    for until, price in GEMINI_PAID_PRICES:
        if d < until:
            return price
    return GEMINI_PAID_PRICES[-1][1]


class Gemini:
    def __init__(self, paid: bool) -> None:
        self.paid = paid
        self.name = "gemini_paid" if paid else "gemini_free"
        self.allowed = frozenset({DataClass.PUBLIC, DataClass.CONTACT}) if paid else frozenset({DataClass.PUBLIC})
        self.key_name = "GEMINI_PAID_API_KEY" if paid else "GEMINI_API_KEY"

    def effective_key(self) -> str:
        k = _env_key(self.key_name)
        if not k and self.paid and PAID_TIER1_ALIAS and ac.gemini_paid_tier1():
            return _env_key("GEMINI_API_KEY")
        return k

    def configured(self) -> bool:
        if self.paid and not (_on("LLM_GEMINI_PAID") or (PAID_TIER1_ALIAS and ac.gemini_paid_tier1())):
            return False
        return bool(self.effective_key())

    def call(self, req: Request, model: str, transport: HttpPost | None = None) -> ac.Result:
        key = _env_key(self.key_name)
        if not key:
            raise ac.NoKey(f"no {self.key_name}", kind="no_key")
        now = req.now or datetime.now(timezone.utc)
        sys_text, user_text = _text_payload(req, redact=not self.paid or req.data_class == DataClass.PUBLIC)
        gen: dict[str, Any] = {"maxOutputTokens": int(req.max_tokens)}
        if req.schema:
            gen["responseMimeType"] = "application/json"
            gen["responseSchema"] = _strip_for_gemini(req.schema)
        body = {"contents": [{"role": "user", "parts": [{"text": user_text}]}], "generationConfig": gen}
        if sys_text:
            body["systemInstruction"] = {"parts": [{"text": sys_text}]}
        payload = json.dumps(body, ensure_ascii=False).encode()
        rid = None
        if self.paid:
            p_in, p_out = gemini_paid_price(now)
            worst = round((len(payload) / ac.CHARS_PER_TOKEN + 500) * p_in / 1e6 + req.max_tokens * p_out / 1e6, 6)
            rid = ac.reserve(model, req.group, req.job, worst, now, provider=self.name)
        else:
            note_request(self.name, now)
        try:
            status, _h, raw = (transport or http_post)(GEMINI_URL.format(model=model), {"content-type": "application/json", "x-goog-api-key": key},
                                                       payload, req.timeout)
        except (TimeoutError, OSError, urllib.error.URLError) as exc:
            if rid:
                ac.settle(rid, None)
            raise ac.ApiError(f"network: {type(exc).__name__}", kind="network", retryable=True) from None
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            data = {}
        if status != 200:
            if rid:
                ac.settle(rid, None)
            raise ac.ApiError(f"HTTP {status} from {self.name}", status=status, kind="rate_limited" if status == 429 else "http", retryable=status in (429,) or status >= 500)
        cand = (data.get("candidates") or [{}])[0] or {}
        finish = str(cand.get("finishReason") or "")
        text = "".join(p.get("text", "") for p in ((cand.get("content") or {}).get("parts") or []) if isinstance(p, dict))
        um = data.get("usageMetadata") or {}
        usage = {"input_tokens": int(um.get("promptTokenCount") or 0), "output_tokens": int(um.get("candidatesTokenCount") or 0)}
        cost = 0.0
        if self.paid:
            p_in, p_out = gemini_paid_price(now)
            cost = round((usage["input_tokens"] * p_in + usage["output_tokens"] * p_out) / 1e6, 6)
            ac.settle(rid, cost, usage=usage)
        else:
            ac.book_free(self.name, model, req.group, req.job, usage=usage, now=now)
        if finish == "MAX_TOKENS":
            raise ac.ApiError("the answer was cut off at max_tokens: discarded", kind="truncated")
        if finish in ("SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII") or not text.strip():
            raise ac.ApiError(f"{self.name} returned no usable answer ({finish or 'empty'})", kind="refusal")
        return ac.Result(text=text, data=_parse_json(text, req.schema), stop_reason=finish or "STOP", usage=usage, cost=cost, model=model, raw=data)


class Groq:
    name = "groq"
    allowed = frozenset({DataClass.PUBLIC})

    def configured(self) -> bool:
        return bool(_env_key("GROQ_API_KEY"))

    def call(self, req: Request, model: str, transport: HttpPost | None = None) -> ac.Result:
        key = _env_key("GROQ_API_KEY")
        if not key:
            raise ac.NoKey("no GROQ_API_KEY", kind="no_key")
        now = req.now or datetime.now(timezone.utc)
        sys_text, user_text = _text_payload(req, redact=True)
        if req.schema:
            sys_text += "\nAnswer with JSON only, matching this JSON schema: " + json.dumps(req.schema)
        body: dict[str, Any] = {"model": model, "messages": [{"role": "system", "content": sys_text}, {"role": "user", "content": user_text}],
                                "max_completion_tokens": int(req.max_tokens)}
        if req.schema:
            body["response_format"] = {"type": "json_object"}
        note_request(self.name, now)
        try:
            status, _h, raw = (transport or http_post)(GROQ_URL, {"content-type": "application/json", "authorization": f"Bearer {key}"},
                                                       json.dumps(body, ensure_ascii=False).encode(), req.timeout)
        except (TimeoutError, OSError, urllib.error.URLError) as exc:
            raise ac.ApiError(f"network: {type(exc).__name__}", kind="network", retryable=True) from None
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            data = {}
        if status != 200:
            raise ac.ApiError(f"HTTP {status} from groq", status=status, kind="rate_limited" if status == 429 else "http", retryable=status == 429 or status >= 500)
        choice = (data.get("choices") or [{}])[0] or {}
        text = str((choice.get("message") or {}).get("content") or "")
        u = data.get("usage") or {}
        usage = {"input_tokens": int(u.get("prompt_tokens") or 0), "output_tokens": int(u.get("completion_tokens") or 0)}
        ac.book_free(self.name, model, req.group, req.job, usage=usage, now=now)
        if choice.get("finish_reason") == "length":
            raise ac.ApiError("the answer was cut off at max_tokens: discarded", kind="truncated")
        if not text.strip():
            raise ac.ApiError("groq returned no answer", kind="refusal")
        return ac.Result(text=text, data=_parse_json(text, req.schema), stop_reason=str(choice.get("finish_reason") or "stop"), usage=usage, cost=0.0, model=model, raw=data)


PROVIDERS: dict[str, Any] = {"anthropic": Anthropic(), "gemini_free": Gemini(paid=False), "gemini_paid": Gemini(paid=True), "groq": Groq()}


def gemini_model() -> str:
    return (os.environ.get("LLM_GEMINI_MODEL") or GEMINI_MODEL_DEFAULT).strip()


def groq_model() -> str:
    return (os.environ.get("LLM_GROQ_MODEL") or GROQ_MODEL_DEFAULT).strip()


# -- routes ----------------------------------------------------------------------------------------------------------------------------
# Each route: an ordered list of (provider, model). "haiku" / "sonnet" resolve to Claude ids ("sonnet" only where anthropic_client.model_chain allows
# it), "flash" to the Gemini model, "gpt-oss" to the Groq model. A step whose provider is not allowed for the payload's data class is skipped.
FREE_FIRST_NORMAL = True
FREE_ROUTES = frozenset({"classify", "listing_text", "comp_check", "brain_digest", "triage", "followup_lean"})
PAID_TIER1_ALIAS = os.environ.get("LLM_GEMINI_PAID_ALIAS", "on").strip().lower() not in ("0", "off", "false", "no")
PAID_TIER1_NONCLOSING_ROUTES = os.environ.get("LLM_PAID_NONCLOSING_ROUTES", "on").strip().lower() not in ("0", "off", "false", "no")
NONCLOSING_PAID_GEMINI_JOBS = frozenset({
    "classify", "triage", "inbound_triage", "listing_text", "comp_check", "brain_digest",
    "extract", "followup_lean", "routine_followup", "standard_followup",
})

ROUTES: dict[str, list[tuple[str, str]]] = {
    "reply":         [("template", ""), ("anthropic", "haiku"), ("anthropic", "sonnet")],
    "classify":      [("gemini_free", "flash"), ("groq", "gpt-oss"), ("gemini_paid", "flash"), ("anthropic", "haiku")],
    "listing_text":  [("gemini_free", "flash"), ("groq", "gpt-oss"), ("gemini_paid", "flash"), ("anthropic", "haiku")],
    "comp_check":    [("gemini_free", "flash"), ("groq", "gpt-oss"), ("gemini_paid", "flash"), ("anthropic", "haiku")],
    "photo":         [("anthropic", "haiku")],
    "brain_digest":  [("gemini_free", "flash"), ("groq", "gpt-oss"), ("gemini_paid", "flash"), ("anthropic", "haiku")],
    "triage":        [("gemini_free", "flash"), ("groq", "gpt-oss"), ("gemini_paid", "flash"), ("anthropic", "haiku")],
    "followup_lean": [("gemini_paid", "flash"), ("groq", "gpt-oss"), ("anthropic", "haiku")],
    "audit":         [("anthropic", "haiku")],
    "packet":        [("anthropic", "sonnet")],
    "web_research":  [("anthropic", "haiku")],
}
REPLY_ROUTES = frozenset({"reply"})
JOB_ROUTE: dict[str, str] = {
    "reply_brain": "reply", "negotiate": "reply", "sms_negotiator": "reply", "priced_reply": "reply", "redraft": "reply",
    "inbound_triage": "classify", "ceo-extract": "classify", "extract": "classify", "triage": "triage",
    "followup_lean": "followup_lean", "routine_followup": "followup_lean", "standard_followup": "followup_lean",
    "listing_text": "listing_text", "mi_underwrite_text": "listing_text", "research": "listing_text",
    "comp_check": "comp_check",
    "inbound_media": "photo", "buyer_photo_privacy": "photo", "photo_condition": "photo", "mi_auto_underwrite": "photo",
    "nightly-scout": "web_research", "nightly-dream": "brain_digest", "inbox-strategist": "brain_digest", "morning-underwrite": "brain_digest",
    "weekly-ceo-audit": "audit", "ceo-strategy": "audit",
    "ready_to_sign_packet": "packet", "counter_strategy": "packet",
    "buyers": "web_research", "listings": "web_research", "comps": "web_research",
}


def route_for(job: str) -> str:
    return JOB_ROUTE.get(job, "classify")


def reply_providers() -> set[str]:
    return {p.strip() for p in (os.environ.get("LLM_REPLY_PROVIDERS") or "anthropic").split(",") if p.strip()} | {"template"}


def _golden_files(provider: str) -> list[Path]:
    d = Path(os.environ.get("LLM_GOLDEN_DIR") or GOLDEN_DIR)
    return sorted(d.glob(f"golden_{provider}_*.json"))


def golden_ok(provider: str) -> bool:
    """A non-Claude provider may write replies only when its newest golden replay passes at least as many cases (as a rate) as Haiku's newest
    one, with zero gate failures. No file for either = refused."""
    if provider in ("anthropic", "template"):
        return True
    mine, haiku = _golden_files(provider), _golden_files("anthropic")
    if not mine or not haiku:
        return False
    try:
        g = json.loads(mine[-1].read_text(encoding="utf-8"))
        h = json.loads(haiku[-1].read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return float(g.get("pass_rate") or 0) >= float(h.get("pass_rate") or 0) and int(g.get("gate_failures", 1)) == 0 and int(g.get("total") or 0) > 0


def reply_provider_ok(provider: str) -> bool:
    return provider in reply_providers() and golden_ok(provider)


def steps(route: str, *, job: str, deal: dict[str, Any] | None, priced: bool, legacy: tuple[str, ...]) -> list[tuple[str, str]]:
    """The concrete (provider, model id) list for one call."""
    if ac.model_policy() == "normal":                            # non-PII classification/extraction/digest routes use free tiers first even before lean cutoff
        anth = [("anthropic", m) for m in (legacy or (ac.pick_model(job, deal=deal),))]
        if FREE_FIRST_NORMAL and route in FREE_ROUTES:
            out = [("gemini_free", gemini_model()), ("groq", groq_model()), *anth]
            seen: set[tuple[str, str]] = set()
            return [s for s in out if not (s in seen or seen.add(s))]
        return anth
    out: list[tuple[str, str]] = []
    chain = ac.model_chain("priced_reply" if (route == "reply" and priced) else job, deal=deal)
    for provider, spec in ROUTES.get(route, ROUTES["classify"]):
        if provider == "anthropic":
            if spec == "sonnet":
                if ac.SONNET in chain and (route != "reply" or priced):
                    out.append(("anthropic", ac.SONNET))
                elif route == "packet":
                    out.append(("anthropic", ac.HAIKU))          # a thin-spread packet: Haiku (Sonnet needs a $10K+ spread)
            else:
                out.append(("anthropic", ac.HAIKU))
        elif provider == "template":
            out.append(("template", "template"))
        elif provider.startswith("gemini"):
            out.append((provider, gemini_model()))
        elif provider == "groq":
            out.append((provider, groq_model()))
    if route in REPLY_ROUTES and reply_provider_ok("gemini_paid") and _on("LLM_GEMINI_PAID"):
        at = next((i for i, s in enumerate(out) if s == ("anthropic", ac.HAIKU)), len(out) - 1) + 1
        out.insert(at, ("gemini_paid", gemini_model()))
    seen: set[tuple[str, str]] = set()
    return [s for s in out if not (s in seen or seen.add(s))]


# -- the one entry point ------------------------------------------------------------------------------------------------------------------
def _template_result(body: str) -> ac.Result:
    res = ac.Result(text=body, data={"body": body}, stop_reason="template", usage={}, cost=0.0, model="template")
    res.provider = "template"                                     # type: ignore[attr-defined]
    return res


def call(*, job: str, group: str, system: Any, messages: list[dict[str, Any]], max_tokens: int, schema: dict[str, Any] | None = None,
         effort: str | None = None, tools: list[dict[str, Any]] | None = None, timeout: float = 120.0, transport: Any = None,
         transports: dict[str, Any] | None = None, now: datetime | None = None, retries: int = 2, allow_provider_fallbacks: bool = True,
         deal: dict[str, Any] | None = None, priced: bool = False, legacy: tuple[str, ...] = (), data_class: DataClass | None = None,
         known_names: tuple[str, ...] = (), template: tuple[str | None, dict[str, Any]] | None = None, force_provider: str | None = None,
         force_model: str | None = None, route: str | None = None, validate: bool = True) -> ac.Result:
    """One model call through the route for `job`. Returns ac.Result (`.provider` names who wrote it; a template has model "template").
    Raises: BudgetExceeded (Anthropic's budget: the caller's held-reply path), ApiError (every step failed: the last error), DataClassRefused
    (a forced provider not allowed for this payload; raised before any network I/O). `validate=False`: a caller that checks the schema itself
    (the negotiator's V1, with its own retry) gets the parsed answer as is; invalid JSON from a non-Claude provider is still an error."""
    now = now or datetime.now(timezone.utc)
    route = route or route_for(job)
    cls = data_class if data_class is not None else classify_payload(system, messages, known_names=known_names)
    cls = max(cls, classify_payload(system, messages, known_names=known_names))          # a caller may only make it stricter
    req = Request(job=job, group=group, system=system, messages=messages, max_tokens=max_tokens, schema=schema, effort=effort, tools=tools,
                  timeout=timeout, now=now, retries=retries, allow_provider_fallbacks=allow_provider_fallbacks, data_class=cls)
    transports = dict(transports or {})
    if transport is not None:
        transports.setdefault("anthropic", transport)
    if not force_provider and FORCE is not None and job != "ping":
        force_provider, force_model = FORCE[0], force_model or FORCE[1]
    if force_provider:
        prov = PROVIDERS.get(force_provider)
        if prov is None:
            raise ac.ApiError(f"unknown provider {force_provider}", kind="no_provider")
        paid_deal_ok = (
            force_provider == "gemini_paid"
            and PAID_TIER1_NONCLOSING_ROUTES
            and ac.gemini_paid_tier1()
            and cls == DataClass.DEAL
            and job in NONCLOSING_PAID_GEMINI_JOBS
        )
        if cls not in prov.allowed and not paid_deal_ok:
            raise DataClassRefused(f"{cls.name} data may not go to {force_provider}", kind="data_class")
        if force_provider == "gemini_paid" and PAID_TIER1_ALIAS and ac.gemini_paid_tier1() and ac.gemini_paid_room(now) <= 0:
            raise ac.BudgetExceeded("Gemini Paid Tier 1 monthly cap reached", kind="daily_cap")
        active_prov = prov
        if force_provider == "gemini_paid" and PAID_TIER1_ALIAS and not _env_key("GEMINI_PAID_API_KEY") and ac.gemini_paid_tier1():
            active_prov = Gemini(paid=True)
            active_prov.key_name = "GEMINI_API_KEY"
        model_id = force_model or (gemini_model() if force_provider.startswith("gemini") else groq_model() if force_provider == "groq" else ac.HAIKU)
        res = _validated(active_prov.call(req, model_id, transports.get(force_provider)), _check(force_provider, schema, validate))
        res.provider = force_provider  # type: ignore[attr-defined]
        return res
        model = force_model or {"anthropic": ac.HAIKU, "groq": groq_model()}.get(force_provider, gemini_model())
        res = _validated(prov.call(req, model, transports.get(force_provider)), _check(force_provider, schema, validate))
        res.provider = force_provider                                # type: ignore[attr-defined]
        return res
    plan = steps(route, job=job, deal=deal, priced=priced, legacy=tuple(legacy))
    last: ac.ApiError | None = None
    for provider, model in plan:
        if provider == "template":
            if template is None or (route in REPLY_ROUTES and priced):
                continue
            from engine import reply_templates
            body = reply_templates.match(template[0], {**template[1], "text": template[1].get("text", "")})
            if body is not None:
                return _template_result(body)
            continue
        prov = PROVIDERS[provider]
        paid_deal_ok = (
            provider == "gemini_paid"
            and PAID_TIER1_NONCLOSING_ROUTES
            and ac.gemini_paid_tier1()
            and cls == DataClass.DEAL
            and job in NONCLOSING_PAID_GEMINI_JOBS
        )
        if cls not in prov.allowed and not paid_deal_ok:
            last = DataClassRefused(f"{cls.name} data may not go to {provider}", kind="data_class")
            continue
        if route in REPLY_ROUTES and provider != "anthropic" and not reply_provider_ok(provider):
            if not (PAID_TIER1_NONCLOSING_ROUTES and job in NONCLOSING_PAID_GEMINI_JOBS and ac.model_policy() == "lean"):
                continue
        if tools and provider != "anthropic":
            continue                                                 # server tools (web search) exist only on Claude
        if provider != "anthropic" and _flatten(system, messages)[1]:
            continue                                                 # images / documents: Claude only
        if not prov.configured():
            last = ac.NoKey(f"{provider} not configured", kind="no_key")
            continue
        if provider == "gemini_paid" and PAID_TIER1_ALIAS and ac.gemini_paid_room(now) <= 0:
            last = ac.BudgetExceeded("Gemini Paid Tier 1 monthly cap reached", kind="daily_cap")
            continue
        if breaker_open(provider, now):
            last = ac.ApiError(f"{provider} skipped (3 failures in a row)", kind="breaker")
            continue
        if provider in ("gemini_free", "groq") and not quota_ok(provider, now):
            last = ac.ApiError(f"{provider} at 85% of its daily request limit", kind="quota")
            continue
        try:
            active_prov = prov
            if provider == "gemini_paid" and PAID_TIER1_ALIAS and not _env_key("GEMINI_PAID_API_KEY") and ac.gemini_paid_tier1():
                active_prov = Gemini(paid=True)
                active_prov.key_name = "GEMINI_API_KEY"
            res = _validated(active_prov.call(req, model, transports.get(provider)), _check(provider, schema, validate))
        except ac.BudgetExceeded as exc:
            if provider == "gemini_paid":
                last = exc
                continue
            raise                                                    # Anthropic's budget: the caller's held-reply / template path
        except ac.NoKey as exc:
            last = exc
            continue
        except ac.ApiError as exc:
            LOGGER.info("llm_router %s %s failed: %s", provider, model, exc.kind)
            if transport_failure(exc):
                note_failure(provider, now)
            last = exc
            continue
        except (OSError, ValueError) as exc:
            note_failure(provider, now)
            last = ac.ApiError(f"{provider}: {type(exc).__name__}", kind="error")
            continue
        note_success(provider)
        res.provider = provider                                      # type: ignore[attr-defined]
        if SPEND_ALERT:
            with contextlib.suppress(Exception):
                spend_alerts(now)
        return res
    raise last or ac.ApiError("no provider could take this call", kind="no_provider")


def gemini_search_grounding(prompt: str, *, system: str = "", model: str | None = None, max_tokens: int = 700,
                            now: datetime | None = None, transport: Any = None, group: str = "enrichment",
                            job: str = "contact_grounding", timeout: float = 25.0) -> dict[str, Any]:
    """Paid Tier 1 Gemini Google Search Grounding (PUBLIC search queries only) capped at $9/mo."""
    now = now or datetime.now(timezone.utc)
    key = _env_key("GEMINI_PAID_API_KEY") or _env_key("GEMINI_API_KEY")
    if not key:
        raise ac.NoKey("Gemini API key not configured", kind="no_key")
    if not (_on("LLM_GEMINI_PAID") or ac.gemini_paid_tier1()):
        raise ac.NoKey("Gemini Paid Tier 1 not enabled", kind="no_key")
    if ac.gemini_paid_room(now) <= 0:
        raise ac.BudgetExceeded("Gemini Paid Tier 1 monthly cap ($9.00) reached", kind="daily_cap")
    use_model = model or gemini_model()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{use_model}:generateContent"
    payload: dict[str, Any] = {
        "contents": [{"role": "user", "parts": [{"text": prompt[:6000]}]}],
        "tools": [{"google_search": {}}],
        "generationConfig": {"maxOutputTokens": max_tokens, "thinkingConfig": {"thinkingBudget": 0}},
    }
    if system.strip():
        payload["systemInstruction"] = {"parts": [{"text": system[:3000]}]}
    post = transport or http_post
    status, _hdrs, raw_bytes = post(
        url,
        {"Content-Type": "application/json", "x-goog-api-key": key},
        json.dumps(payload).encode("utf-8"),
        timeout,
    )
    if status == 429:
        raise ac.ApiError("Gemini search grounding rate limited", status=status, kind="rate_limited", retryable=True)
    if status >= 400:
        raise ac.ApiError(f"Gemini search grounding HTTP {status}", status=status, kind="http", retryable=status >= 500)
    data = json.loads(raw_bytes.decode("utf-8"))
    cand = ((data.get("candidates") or [{}])[0]) or {}
    parts = ((cand.get("content") or {}).get("parts") or [])
    text = "\n".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip()
    meta = cand.get("groundingMetadata") or {}
    chunks = []
    for ch in meta.get("groundingChunks") or []:
        web = ch.get("web") if isinstance(ch, dict) else None
        if isinstance(web, dict) and web.get("uri"):
            chunks.append({"uri": str(web["uri"]), "title": str(web.get("title") or "")})
    usage_meta = data.get("usageMetadata") or {}
    in_tok = int(usage_meta.get("promptTokenCount") or 0)
    out_tok = int(usage_meta.get("candidatesTokenCount") or 0) + int(usage_meta.get("thoughtsTokenCount") or 0)
    p_in, p_out = gemini_paid_price(now)
    cost = round((in_tok / 1_000_000.0) * p_in + (out_tok / 1_000_000.0) * p_out + 0.002, 6)
    usage = {"input_tokens": in_tok, "output_tokens": out_tok}
    ac.book_provider_spend("gemini_paid", use_model, group, job, cost=cost, usage=usage, note="google_search_grounding", now=now)
    return {"text": text, "chunks": chunks, "queries": list(meta.get("webSearchQueries") or []), "usage": usage, "cost": cost, "model": use_model}


# -- once-a-day spend alerts ---------------------------------------------------------------------------------------------------------------
def _once(kind: str, now: datetime) -> bool:
    day = ac.et_day(now)

    def claim(raw: dict[str, Any]) -> bool:
        cell = raw.setdefault("llm_alerts", {})
        if cell.get(kind) == day:
            return False
        cell[kind] = day
        return True
    return bool(_flags_edit(claim))


def spend_alerts(now: datetime | None = None, *, deliver: Callable[[str, str], Any] | None = None) -> list[str]:
    """One [AI-BUDGET] alert a day at 80% of the paced daily cap, and one a day once the cycle credit is used up. Returns the subjects staged."""
    now = now or datetime.now(timezone.utc)
    if ac.budget_mode() != "cycle":
        return []
    rep = ac.budget_report(now)
    cyc = rep.get("cycle") or {}
    out: list[str] = []
    if cyc.get("used_up"):
        if _once("cycle_used_up", now):
            out.append(("cycle credit used up", f"The Claude API credit for this billing cycle is used up (${cyc['spent_usd']:.2f} of ${cyc['cap_usd']:.2f}). "
                        f"Until {cyc['end'][:10]} replies go out as templates or wait in the approval queue; nothing crashes."))
    elif rep["daily_cap_usd"] > 0 and rep["today_usd"] >= ac.ALERT_AT * rep["daily_cap_usd"] and _once("daily_80", now):
        out.append(("80% of today's cap", f"AI spend today ${rep['today_usd']:.2f} of ${rep['daily_cap_usd']:.2f} (80% reached). Replies keep their 60% share; "
                    "research and digests stop first."))
    subjects = []
    for tail, body in out:
        subjects.append("[AI-BUDGET] " + tail)
        if deliver:
            deliver("[AI-BUDGET] " + tail, body)
        else:
            from engine import desk_alerts
            with contextlib.suppress(Exception):
                desk_alerts.emit("AI-BUDGET", f"{tail} {ac.et_day(now)}", body)
    return subjects


# -- ping-all ---------------------------------------------------------------------------------------------------------------------------
def ping_all(*, transports: dict[str, Any] | None = None, now: datetime | None = None) -> list[str]:
    """One tiny PUBLIC call per configured provider: "provider model ok|error <code>". Never prints a key."""
    lines = []
    msgs = [{"role": "user", "content": "Reply with the single word OK."}]
    for name, prov in PROVIDERS.items():
        model = {"anthropic": ac.HAIKU, "groq": groq_model()}.get(name, gemini_model())
        if not prov.configured():
            lines.append(f"{name} {model} error no_key")
            continue
        try:
            res = call(job="ping", group="other", system="Answer with one word.", messages=msgs, max_tokens=1024, force_provider=name, force_model=model,
                       transports=transports, now=now, retries=0, data_class=DataClass.PUBLIC)
            lines.append(f"{name} {res.model} ok")
        except ac.ApiError as exc:
            lines.append(f"{name} {model} error {exc.kind or exc.status or type(exc).__name__}")
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="the v6.4 LLM router")
    ap.add_argument("--ping-all", action="store_true", help="one tiny PUBLIC call per configured provider")
    ap.add_argument("--routes", action="store_true", help="print the route table")
    args = ap.parse_args(argv)
    if args.ping_all:
        for line in ping_all():
            print(line)
        return 0
    if args.routes:
        print(json.dumps(ROUTES, indent=1))
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
