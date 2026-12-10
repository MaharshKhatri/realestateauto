"""Bounded, source-backed research through the existing Anthropic spend ledger."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
from datetime import datetime, timezone
from functools import lru_cache
from urllib.parse import urlparse

import requests

from engine import anthropic_client as ac, desk_state


def model_for(role):
    """lean (v6.4): Haiku for every role, no model-list request. normal: the priced model the account lists for the role."""
    from engine import llm_router
    if llm_router.lean():
        if not ac.api_key():
            raise ac.NoKey("Anthropic credentials unavailable", kind="no_key")
        return ac.pick_model(role)
    return _listed_model(role)


model_for.cache_clear = lambda: _listed_model.cache_clear()          # type: ignore[attr-defined]  (the old lru_cache handle callers clear)


@lru_cache(maxsize=8)
def _listed_model(role):
    key = ac.api_key()
    if not key:
        raise ac.NoKey("Anthropic credentials unavailable", kind="no_key")
    known = {"research": (ac.SONNET,), "reasoning": (ac.OPUS, ac.SONNET),
             "vision": (ac.SONNET,), "fast": (ac.HAIKU,)}[role]
    configured = os.getenv(f"ANTHROPIC_{role.upper()}_MODEL") or (os.getenv("ANTHROPIC_MODEL") if role == "research" else None)
    if configured and role in ("fast","vision","research") and not any(configured.startswith(base) for base in known):
        configured = None
    headers = {"x-api-key": key, "anthropic-version": ac.API_VERSION}
    available = set()
    params = {"limit": 100}
    for _ in range(8):
        resp = requests.get("https://api.anthropic.com/v1/models", headers=headers, params=params, timeout=10)
        resp.raise_for_status()
        page = resp.json()
        available.update(m["id"] for m in page["data"])
        if not page.get("has_more"):
            break
        params["after_id"] = page["last_id"]
    for name in (configured, *known):
        if name and name in available and name in ac.PRICES:
            return name
    # Dated revisions of a priced model retain the price for that model.
    for base in known:
        revisions = sorted((n for n in available if re.fullmatch(re.escape(base) + r"-\d{8}", n)), reverse=True)
        if revisions:
            name = revisions[0]
            ac.PRICES[name] = ac.PRICES[base]
            ac.WRITE_1H[name] = ac.WRITE_1H[base]
            return name
    raise ac.ApiError("No available model with a configured price", kind="no_model")


FIELDS = {
    "buyers": ("name", "company", "email", "phone", "role", "city", "state", "zip", "source_url"),
    "listings": ("Address", "City", "State", "ZIP", "Ask Price", "DOM", "Condition", "Beds", "Baths", "Sqft",
                 "ARV", "Agent Name", "Agent Direct Email", "Agent Phone", "Source URL", "Sold Comps"),
    "comps": ("address", "zip", "sold_price", "sale_date", "sqft", "source_url"),
}
FRANCHISE = re.compile(r"homevestors|we buy ugly houses|opendoor|offerpad|orchard", re.I)


def search(kind, target, now, *, limit=6):
    keys = FIELDS[kind]
    row = {"type": "object", "properties": {k: {"type": "string"} for k in keys},
           "required": list(keys), "additionalProperties": False}
    schema = {"type": "object", "properties": {"rows": {"type": "array", "items": row}},
              "required": ["rows"], "additionalProperties": False}
    tasks = {
        "buyers": "Find independent local cash rehabbers, recent flip listing agents, REIA/JV desks, lenders and investor property managers in this ZIP/metro. Exclude national franchises. Use business contacts published by their owners. Leave missing contact fields empty.",
        "listings": "Find active distressed $50,000-$215,000 listings, prioritizing back on market, 15%+ cumulative cuts, vacant/as-is/duplex 60+ DOM, estate or absentee. Include actual asking price, days on market, direct listing contact and dated nearby closed sales with URLs. Do not invent ARV, contacts, status or comps.",
        "comps": "Find dated, comparable CLOSED sales within six months near the subject, similar use, size and condition. Use final sale price, source URL, ZIP and square footage. Exclude active asks, AVMs and withdrawn listings.",
    }
    from engine import llm_router
    if kind == "comps" and llm_router.lean():
        return [], 0.0, "comps_only"                                 # v6.4 lean: deal comps come from the deterministic comps math, never a model
    prompt = tasks[kind] + f" Today is {now.date()}. At most {limit} rows. Every row must have a source from the search results."
    result = llm_router.call(job=kind, group="disposition", system=ac.SANDBOX_RULE + "\n" + prompt,
                             messages=[{"role": "user", "content": ac.untrusted("market and facts", json.dumps(target))}],
                             tools=[{"type": "web_search_20250305", "name": "web_search", "max_uses": 1}],
                             schema=schema, max_tokens=2300, timeout=75, retries=0, now=now, legacy=(model_for("research"),))
    rows = (result.data or {}).get("rows")
    if not isinstance(rows, list) or not all(isinstance(r, dict) and set(r) == set(keys) and all(isinstance(v, str) for v in r.values()) for r in rows):
        raise ac.ApiError("Invalid research output", kind="bad_schema")
    blocks = result.raw.get("content") or []
    urls = {r.get("url", "").rstrip("/") for b in blocks if b.get("type") == "web_search_tool_result"
            and isinstance(b.get("content"), list) for r in b["content"] if isinstance(r, dict)}
    if not urls:
        raise ac.ApiError("Web search returned no usable sources", kind="no_search_results")
    return [r for r in rows[:limit] if (r.get("source_url") or r.get("Source URL") or "").rstrip("/") in urls
            and not (kind == "buyers" and FRANCHISE.search(" ".join(r.values())))], result.cost, result.model


def stage_listings(rows):
    if not rows:
        return None
    from engine import research_inbox
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=FIELDS["listings"])
    writer.writeheader()
    writer.writerows(rows)
    content = out.getvalue()
    path = research_inbox.inbox_dir() / ("seller-research-" + hashlib.sha256(content.encode()).hexdigest()[:20] + ".csv")
    if not path.exists():
        desk_state.atomic(path, content)
    return path
