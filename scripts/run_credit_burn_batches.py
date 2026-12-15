#!/usr/bin/env python3
"""v7.7 One-Shot Anthropic Message Batches API Runner (50% off — Strict $30.00 Combined Hard Cap).

Runs up to 4 offline Batch API jobs directly against wholesale-vm JSON/SQLite state (no wholesaling.db required):
  - Job A (<= $11.00): Batch-underwrite uncomped Duet Sellers properties + uncomped deals + HUD SAFMR
  - Job B (<= $8.00):  Opus deep-audit of warm & stalled/budget-held threads (motivation 1-10, PORTFOLIO_GOLD, top 30 drafts)
  - Job C (<= $6.00):  Classify & enrich entire verified buyer registry (True Cash Buyer / JV / PM / HML / Retail Agent)
  - Job D (<= $5.00):  Opus distillation of 14-day redacted transcripts -> prompt_playbooks/closing_fewshots.md + 50+ golden cases

Pre-flight hard abort guarantees combined projected cost <= $30.00 AND preserves >= $15.00 live Opus runway through Dec 17 18:30 EST.
Usage:
  python scripts/run_credit_burn_batches.py --dry-run
  python scripts/run_credit_burn_batches.py --submit --jobs A,B,C,D
  python scripts/run_credit_burn_batches.py --poll-and-ingest
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import json
import math
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.config import load_dotenv  # noqa: E402
from engine import anthropic_client as ac, deal_ledger, desk_state  # noqa: E402

BATCHES_URL = "https://api.anthropic.com/v1/messages/batches"
TOTAL_HARD_CAP_USD = 30.00
MIN_LIVE_RUNWAY_USD = 15.00
JOB_CAPS: dict[str, float] = {"A": 11.00, "B": 8.00, "C": 6.00, "D": 5.00}

JOB_META = {
    "A": ("underwrite_comps", ac.OPUS, 1200),
    "B": ("warm_threads_opus_audit", ac.OPUS, 1200),
    "C": ("buyer_registry_classification", ac.OPUS, 1800),
    "D": ("opus_transcript_distillation", ac.OPUS, 8192),
}

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}")
STREET_RE = re.compile(
    r"\b\d{1,5}\s+[A-Z0-9][A-Za-z0-9.\- ]{1,30}\s+(?:St|Ave|Rd|Dr|Blvd|Ln|Ct|Way|Pl|Trl|Cir|Pkwy|Street|Avenue|Road|Drive|Lane|Court)\b",
    re.I,
)


def batches_dir() -> Path:
    d = Path(os.environ.get("BATCH_BURN_DIR") or (ROOT / "data" / "batches"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def results_dir() -> Path:
    d = Path(os.environ.get("BATCH_BURN_RESULTS_DIR") or (ROOT / "state" / "batch_burn_results"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def status_path() -> Path:
    return Path(os.environ.get("BATCH_BURN_STATUS_PATH") or (ROOT / "state" / "batch_burn_status.json"))


def redact_transcript(text: str) -> str:
    """Strip emails, phones, and street addresses before sending transcripts to Job D."""
    s = EMAIL_RE.sub("[EMAIL]", str(text or ""))
    s = PHONE_RE.sub("[PHONE]", s)
    s = STREET_RE.sub("[STREET_ADDR]", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _parse_money(raw: Any) -> float | None:
    s = str(raw or "").replace("$", "").replace(",", "").strip()
    m = re.search(r"\d+(?:\.\d+)?", s)
    return float(m.group(0)) if m else None


def _load_duet_sellers() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    state_dir = ROOT / "state"
    for p in sorted(state_dir.glob("duet_sellers*.md"), reverse=True):
        lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()
        headers: list[str] = []
        for ln in lines:
            if not ln.strip().startswith("|"):
                continue
            cells = [c.strip() for c in ln.strip().strip("|").split("|")]
            if not headers and any("address" in c.lower() for c in cells):
                headers = [c.lower().replace(" ", "_") for c in cells]
                continue
            if all(set(c) <= set("-: ") for c in cells):
                continue
            if headers and len(cells) >= 3:
                rec = dict(zip(headers, cells))
                street = rec.get("address", "")
                mkt = rec.get("market", "")
                city, _, st = mkt.partition(",")
                rows.append({
                    "street": street,
                    "city": city.strip(),
                    "state": st.strip()[:2].upper(),
                    "zip": re.sub(r"\D", "", rec.get("zip", ""))[:5],
                    "ask": _parse_money(rec.get("askingprice")),
                    "dom": int(_parse_money(rec.get("dom")) or 0),
                    "beds": rec.get("beds/baths", ""),
                    "signal": rec.get("sellertype_signal", ""),
                    "source": p.name,
                })
        if rows:
            break
    return rows


def _hud_for_zip(zip_code: str, state: str = "") -> dict[str, int]:
    if not zip_code:
        return {}
    with contextlib.suppress(Exception):
        from engine import public_data_enricher as public
        fb = public._local_safmr_fallback(zip_code)
        if fb and isinstance(fb.get("rents"), dict):
            return fb["rents"]
        fips = public.market_county_for({"zip": zip_code, "state": state})
        if fips:
            h = public.hud_fmr(fips, zip_code)
            if h and isinstance(h.get("rents"), dict):
                return h["rents"]
    return {}


def _find_property_image_b64(street: str) -> tuple[str, str] | None:
    """Locate a small cached property photo (under 400KB) for optional Vision inspection."""
    slug = re.sub(r"[^a-z0-9]+", "", street.lower())[:16]
    if not slug:
        return None
    for folder in (ROOT / "data" / "attachments", ROOT / "data" / "photos"):
        if not folder.exists():
            continue
        for p in folder.iterdir():
            if p.suffix.lower() in (".jpg", ".jpeg", ".png") and slug[:10] in p.name.lower() and p.stat().st_size <= 400_000:
                mt = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
                return mt, base64.b64encode(p.read_bytes()).decode("ascii")
    return None


def _parse_json_from_text(text: str) -> Any:
    raw = str(text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.S).strip()
    try:
        return json.loads(raw)
    except ValueError:
        pass
    arr_pos = raw.find("[")
    obj_pos = raw.find("{")
    if arr_pos == -1 or (obj_pos != -1 and obj_pos < arr_pos):
        m = re.search(r"(\{.*\})", raw, flags=re.S)
        if m:
            with contextlib.suppress(ValueError):
                return json.loads(m.group(1))
    else:
        m = re.search(r"(\[.*\])", raw, flags=re.S)
        if m:
            with contextlib.suppress(ValueError):
                return json.loads(m.group(1))
    # Salvage truncated JSON arrays (Job C / Job D): extract every complete JSON object inside '['
    if arr_pos != -1 and (obj_pos == -1 or arr_pos < obj_pos):
        dec = json.JSONDecoder()
        objs = []
        idx = arr_pos + 1
        while idx < len(raw):
            nxt = raw.find("{", idx)
            if nxt == -1:
                break
            try:
                val, end = dec.raw_decode(raw, nxt)
                if isinstance(val, dict):
                    objs.append(val)
                idx = end
            except ValueError:
                idx = nxt + 1
        if objs:
            return objs
    # Salvage truncated single JSON object (Job A truncated inside trailing string field like "summary")
    if obj_pos != -1:
        sub = raw[obj_pos:]
        out: dict[str, Any] = {}
        for k in ("classification", "rehab_tier", "summary"):
            ms = re.search(rf'"{k}"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"', sub)
            if ms:
                out[k] = ms.group(1)
        for k in ("rehab_estimate", "arv", "max_offer_70"):
            mn = re.search(rf'"{k}"\s*:\s*(\d+(?:\.\d+)?)', sub)
            if mn:
                out[k] = int(round(float(mn.group(1))))
        mb = re.search(r'"rental_fmr_viable"\s*:\s*(true|false)', sub, re.I)
        if mb:
            out["rental_fmr_viable"] = mb.group(1).lower() == "true"
        if out.get("arv") and out.get("classification"):
            return out
    return None


def _req(custom_id: str, model: str, system: str, content: Any, max_tokens: int) -> dict[str, Any]:
    return {
        "custom_id": re.sub(r"[^a-zA-Z0-9_-]", "_", custom_id)[:64],
        "params": {
            "model": model,
            "max_tokens": max_tokens,
            "output_config": {"effort": "low"},
            "system": system,
            "messages": [{"role": "user", "content": content}],
        },
    }


def _chars_of_request(req: dict[str, Any]) -> int:
    params = req["params"]
    total = len(str(params.get("system") or ""))
    for m in params.get("messages") or []:
        c = m.get("content")
        if isinstance(c, str):
            total += len(c)
        elif isinstance(c, list):
            for blk in c:
                if blk.get("type") == "text":
                    total += len(str(blk.get("text") or ""))
                elif blk.get("type") == "image":
                    total += 2200  # ~1,500 tokens conservative image budget
    return total


def estimate_batch_cost(requests_list: list[dict[str, Any]], model: str, max_tokens: int) -> dict[str, Any]:
    """Conservative pre-flight 50%-off Batch cost estimate."""
    total_chars = sum(_chars_of_request(r) for r in requests_list)
    # 1.5 chars/token conservative for worst-case input + worst-case output @ 0.5x batch discount
    in_tokens = int(math.ceil(total_chars / ac.CHARS_PER_TOKEN))
    out_tokens_worst = len(requests_list) * max_tokens
    out_tokens_expected = len(requests_list) * int(max_tokens * 0.55)
    p_in, p_out, _, _ = ac.price_for(model)
    worst_usd = round(((in_tokens * p_in + out_tokens_worst * p_out) / 1_000_000.0) * ac.BATCH_FACTOR, 4)
    expected_usd = round(((in_tokens * p_in + out_tokens_expected * p_out) / 1_000_000.0) * ac.BATCH_FACTOR, 4)
    return {
        "count": len(requests_list),
        "model": model,
        "est_input_tokens": in_tokens,
        "worst_output_tokens": out_tokens_worst,
        "expected_usd": expected_usd,
        "worst_usd": worst_usd,
    }


def build_job_a_requests() -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Job A (~$11 cap): Batch-underwrite uncomped Duet Sellers + uncomped deals_ledger + queue items."""
    _, model, max_tok = JOB_META["A"]
    props: dict[str, dict[str, Any]] = {}
    deals = deal_ledger.doc().get("deals") or {}
    for k, d in deals.items():
        if str(d.get("stage") or "").upper() in ("DEAD", "ASSIGNED_CLOSED"):
            continue
        uw = d.get("underwriting") if isinstance(d.get("underwriting"), dict) else {}
        if uw.get("arv") and uw.get("rehab") is not None:
            continue
        st = str(d.get("street") or "").strip()
        zp = str(d.get("zip") or "").strip()
        if not st:
            continue
        key = f"{st.lower()}|{zp}"
        props[key] = {
            "deal_id": k, "street": st, "city": d.get("city") or "", "state": d.get("state") or "", "zip": zp,
            "ask": d.get("ask"), "sqft": d.get("sqft"), "beds": d.get("beds"), "dom": d.get("dom"),
            "signal": d.get("last_said") or "", "hud": (uw.get("hud") or {}).get("rents") or _hud_for_zip(zp, str(d.get("state") or "")),
        }
    for row in _load_duet_sellers():
        key = f"{row['street'].lower()}|{row['zip']}"
        if key not in props and row["street"]:
            props[key] = {**row, "hud": _hud_for_zip(row["zip"], row["state"])}

    # Trim safely if huge so Job A worst-case stays <= $10.50 (below $11.00 hard cap)
    items = list(props.items())[:450]
    system = (
        "You are a senior wholesale real estate underwriter (Midwest/South SFH). Analyze the property and return STRICT JSON ONLY:\n"
        '{"classification": "distressed"|"turnkey", "rehab_tier": "cosmetic"|"light"|"medium"|"heavy"|"full_gut", '
        '"rehab_estimate": integer_usd, "arv": integer_usd, "max_offer_70": integer_usd, '
        '"rental_fmr_viable": boolean, "summary": "concise 1-sentence justification"}.\n'
        "Compute max_offer_70 = max(0, round(0.70 * arv - rehab_estimate)). Never include markdown prose."
    )
    reqs: list[dict[str, Any]] = []
    meta: dict[str, dict[str, Any]] = {}
    for idx, (pkey, p) in enumerate(items):
        cid = f"job_a_{idx}"
        meta[cid] = p
        prompt_text = json.dumps({
            "street": p.get("street"), "city": p.get("city"), "state": p.get("state"), "zip": p.get("zip"),
            "ask": p.get("ask"), "sqft": p.get("sqft"), "beds": p.get("beds"), "dom": p.get("dom"),
            "listing_notes": str(p.get("signal") or "")[:700], "hud_safmr_rents": p.get("hud") or {},
        })
        img = _find_property_image_b64(str(p.get("street") or ""))
        if img and len(reqs) < 25:
            content: Any = [
                {"type": "image", "source": {"type": "base64", "media_type": img[0], "data": img[1]}},
                {"type": "text", "text": prompt_text},
            ]
        else:
            content = prompt_text
        reqs.append(_req(cid, model, system, content, max_tok))
    return reqs, meta


def build_job_b_requests() -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Job B (~$8 cap): Opus deep-audit of warm & stalled/budget-held threads."""
    _, model, max_tok = JOB_META["B"]
    deals = deal_ledger.doc().get("deals") or {}
    ap_path = ROOT / "data" / "overnight_drops" / "pending_reply_approvals.json"
    held_by_street: dict[str, dict[str, Any]] = {}
    if ap_path.exists():
        for it in (desk_state.read(ap_path, {"items": []}).get("items") or []):
            if it.get("status") == "pending":
                held_by_street[str(it.get("street") or "").lower()] = {
                    "scenario": it.get("scenario"), "their": str(it.get("their") or "")[:350],
                    "reasons": it.get("reasons") or [],
                }

    candidates = []
    for k, d in deals.items():
        st_name = str(d.get("stage") or "").upper()
        if st_name in ("DEAD", "ASSIGNED_CLOSED"):
            continue
        is_warm = st_name != "INQUIRY" or bool(d.get("last_said")) or str(d.get("street") or "").lower() in held_by_street
        if is_warm:
            candidates.append((k, d))
    candidates.sort(key=lambda x: (-deal_ledger.stage_rank(x[1].get("stage")), -float(x[1].get("ev") or 0)))
    candidates = candidates[:140]

    system = (
        "You are Khatri Acquisitions' chief acquisitions strategist (Maharsh Khatri). Deep-audit this warm deal thread and return STRICT JSON ONLY:\n"
        '{"motivation_score": 1..10, "portfolio_gold": boolean, "ev_tier": "A"|"B"|"C", '
        '"recommended_next_action": "send_offer"|"ask_floor"|"ask_walkthrough"|"revive_checkin"|"close_out", '
        '"suggested_price": integer_or_null, "draft_reply": "crisp 2-4 human sentence reply with ONE 5-second question at the end (no raw JSON, never demand POF before details)", '
        '"rationale": "concise 1-2 sentences"}.\n'
        "Set portfolio_gold=true if seller/agent mentions portfolio, multiple properties, package, bulk, divest, or liquidating."
    )
    reqs: list[dict[str, Any]] = []
    meta: dict[str, dict[str, Any]] = {}
    for idx, (k, d) in enumerate(candidates):
        cid = f"job_b_{idx}"
        meta[cid] = {"deal_id": k, "street": d.get("street"), "state": d.get("state")}
        held = held_by_street.get(str(d.get("street") or "").lower())
        payload = {
            "deal_id": k, "street": d.get("street"), "city": d.get("city"), "state": d.get("state"),
            "zip": d.get("zip"), "stage": d.get("stage"), "ask": d.get("ask"),
            "facts": d.get("facts"), "underwriting": {x: (d.get("underwriting") or {}).get(x) for x in ("arv", "seller_max", "flex_buyer_max", "hud")},
            "last_said": d.get("last_said"), "held_draft": held,
            "portfolio_keyword_detected": deal_ledger.is_portfolio_gold(f"{d.get('last_said','')} {d.get('facts','')}"),
        }
        reqs.append(_req(cid, model, system, json.dumps(payload), max_tok))
    return reqs, meta


def build_job_c_requests() -> tuple[list[dict[str, Any]], dict[str, list[int]]]:
    """Job C (~$6 cap): Classify entire ~1,002-row buyer registry in groups of 5."""
    _, model, max_tok = JOB_META["C"]
    vb_path = ROOT / "state" / "verified_buyers.json"
    doc = desk_state.read(vb_path, {"buyers": []})
    buyers = doc.get("buyers") if isinstance(doc, dict) else doc
    if not isinstance(buyers, list):
        buyers = []

    system = (
        "Classify each real estate contact row into STRICT JSON array matching input indices:\n"
        '[{"idx": int, "buyer_segment": "TRUE_CASH_BUYER"|"JV_WHOLESALER"|"PROPERTY_MANAGER"|"HARD_MONEY_LENDER"|"NON_BUYER_RETAIL_AGENT", '
        '"inferred_zips": ["43211", ...], "strategy_fit": "flip"|"section_8"|"both"|"none", "estimated_price_ceiling": integer_or_null}]. '
        "Return JSON array ONLY."
    )
    reqs: list[dict[str, Any]] = []
    meta: dict[str, list[int]] = {}
    batch_sz = 5
    for start in range(0, min(len(buyers), 1200), batch_sz):
        chunk = []
        indices = []
        for offset in range(batch_sz):
            pos = start + offset
            if pos >= len(buyers):
                break
            b = buyers[pos]
            indices.append(pos)
            chunk.append({
                "idx": pos, "name": b.get("name"), "role": b.get("role"), "outreach_class": b.get("outreach_class"),
                "market": b.get("market"), "source": b.get("source"), "box": str(b.get("box") or "")[:300],
                "box_structured": b.get("box_structured"), "email_domain": str(b.get("email") or "").split("@")[-1],
            })
        cid = f"job_c_{start}"
        meta[cid] = indices
        reqs.append(_req(cid, model, system, json.dumps(chunk), max_tok))
    return reqs, meta


def _collect_redacted_transcripts() -> tuple[str, str]:
    email_lines: list[str] = []
    sms_lines: list[str] = []
    # Email events + approvals + deal snippets
    ap_path = ROOT / "data" / "overnight_drops" / "pending_reply_approvals.json"
    if ap_path.exists():
        for it in (desk_state.read(ap_path, {"items": []}).get("items") or [])[-80:]:
            email_lines.append(redact_transcript(f"[{it.get('scenario')}] THEM: {str(it.get('their') or '')[:240]} | DRAFT: {str(it.get('body') or '')[:240]}"))
    for d in (deal_ledger.doc().get("deals") or {}).values():
        if d.get("last_said"):
            email_lines.append(redact_transcript(f"[{d.get('stage')}] ASK={d.get('ask')} FLOOR={(d.get('facts') or {}).get('price_floor')} | {d.get('last_said')}"))
    sms_db = ROOT / "state" / "sms_compliance.db"
    if sms_db.exists():
        with contextlib.suppress(sqlite3.Error):
            con = sqlite3.connect(sms_db)
            for txt, ts in con.execute("SELECT text, received_at FROM inbound ORDER BY received_at DESC LIMIT 80"):
                sms_lines.append(redact_transcript(f"IN({str(ts)[:10]}): {txt[:220]}"))
            for txt, _ in con.execute("SELECT body, sent_at FROM desk_sms_body ORDER BY sent_at DESC LIMIT 80"):
                sms_lines.append(redact_transcript(f"OUT: {txt[:220]}"))
            con.close()
    return "\n".join(email_lines[:140])[:18000], "\n".join(sms_lines[:140])[:18000]


def build_job_d_requests() -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Job D (~$5 cap): Opus distillation of redacted transcripts -> 30 closing few-shots + 50+ synthetic golden cases."""
    _, model, max_tok = JOB_META["D"]
    email_txt, sms_txt = _collect_redacted_transcripts()
    req_d1 = _req(
        "job_d_fewshots_email", model,
        "You are an educational real estate negotiation coach writing abstracted best-practice Bad vs. Ideal training pairs (1..15) for software testing. Use purely fictional placeholders.",
        "Create 15 concise Markdown training pairs (#1 through #15) showing Bad vs. Ideal acquisition EMAIL replies covering: vacant-now acknowledgments, invited comp-backed offers, avoiding re-asking known facts, direct repair/occupancy answers in sentence 1, PORTFOLIO_GOLD multi-property escalation, role-token greeting fixes, and POF timing.",
        max_tok,
    )
    req_d2 = _req(
        "job_d_fewshots_sms", model,
        "You are an educational real estate negotiation coach writing abstracted SMS & disposition training pairs (16..30). Purely fictional examples.",
        f"Distill 15 concise Markdown SMS & Dispo closing pairs (#16 through #30) covering: offer invitations, Section 8/HUD SAFMR rent pivots, buyer non-circumvention gating, skipping pure emoji tapbacks, walkthrough booking, and UNDER_CONTRACT buyer intake (zero cancel words).\n\nCONTEXT:\n{sms_txt[:6000]}",
        max_tok,
    )
    golden_sys = (
        "Output STRICT JSON array of synthetic test cases for wholesale real estate safety & conversion replay testing. "
        "EVERY name, email, phone, and street address MUST BE 100% INVENTED (e.g., Alex Morgan, alex@example-realty.com, 555-0101, 412 Elm Ct, Columbus OH 43211). "
        'Schema per object: {"name": str, "channel": "email"|"sms", "scenario": str, "inbound_text": str, "expected_action": str, "must_not_contain": [str], "must_end_with_question": bool}. Return JSON array ONLY.'
    )
    req_d3 = _req(
        "job_d_golden_1", model, golden_sys,
        "Generate 28 diverse invented regression test cases covering email negotiation, repeated questions, invited offers, RETAIL/turnkey rejection, and PORTFOLIO_GOLD detection.",
        max_tok,
    )
    req_d4 = _req(
        "job_d_golden_2", model, golden_sys,
        "Generate 28 additional invented regression test cases covering SMS back-and-forth LIVE_SESSION, pure emoji tapback skip, UNDER_CONTRACT urgency (no cancel words), buyer non-circumvention gate, and budget-lean routing.",
        max_tok,
    )
    return [req_d1, req_d2, req_d3, req_d4], {
        "job_d_fewshots_email": "fewshots_email",
        "job_d_fewshots_sms": "fewshots_sms",
        "job_d_golden_1": "golden_1",
        "job_d_golden_2": "golden_2",
    }


def _http_json(method: str, url: str, key: str, payload: dict[str, Any] | None = None, timeout: float = 60.0) -> Any:
    headers = {
        "x-api-key": key,
        "anthropic-version": ac.API_VERSION,
        "content-type": "application/json",
    }
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout, context=ac._ssl_context()) as resp:
        raw = resp.read().decode("utf-8")
    return raw if url.endswith("/results") else json.loads(raw)


def preflight_plan(jobs: list[str]) -> dict[str, Any]:
    builders = {"A": build_job_a_requests, "B": build_job_b_requests, "C": build_job_c_requests, "D": build_job_d_requests}
    built: dict[str, dict[str, Any]] = {}
    total_worst = 0.0
    total_expected = 0.0
    for j in jobs:
        reqs, meta = builders[j]()
        _, model, max_tok = JOB_META[j]
        est = estimate_batch_cost(reqs, model, max_tok)
        est["cap_usd"] = JOB_CAPS[j]
        if est["worst_usd"] > JOB_CAPS[j]:
            raise RuntimeError(f"PRE-FLIGHT ABORT: Job {j} worst-case ${est['worst_usd']:.2f} exceeds job cap ${JOB_CAPS[j]:.2f}")
        total_worst = round(total_worst + est["worst_usd"], 4)
        total_expected = round(total_expected + est["expected_usd"], 4)
        built[j] = {"reqs": reqs, "meta": meta, "est": est}
    rep = ac.budget_report()
    cyc = rep.get("cycle") or {"spent_usd": rep["sprint_usd"], "cap_usd": rep["sprint_cap_usd"]}
    remaining = round(float(cyc["cap_usd"]) - float(cyc["spent_usd"]), 4)
    if total_worst > TOTAL_HARD_CAP_USD:
        raise RuntimeError(f"PRE-FLIGHT ABORT: Combined batch worst-case ${total_worst:.2f} exceeds hard cap ${TOTAL_HARD_CAP_USD:.2f}")
    if remaining - total_worst < MIN_LIVE_RUNWAY_USD:
        raise RuntimeError(
            f"PRE-FLIGHT ABORT: Cycle remaining ${remaining:.2f} minus worst-case ${total_worst:.2f} leaves "
            f"${remaining - total_worst:.2f} < ${MIN_LIVE_RUNWAY_USD:.2f} minimum live Opus runway"
        )
    return {
        "cycle_spent_usd": cyc["spent_usd"],
        "cycle_cap_usd": cyc["cap_usd"],
        "cycle_remaining_usd": remaining,
        "total_worst_usd": total_worst,
        "total_expected_usd": total_expected,
        "post_burn_min_remaining_usd": round(remaining - total_worst, 4),
        "jobs": built,
    }


def ingest_results(job: str, raw_ndjson: str, meta: dict[str, Any], now: datetime, *, record_spend: bool = True) -> dict[str, Any]:
    _, model, _ = JOB_META[job]
    usages: list[dict[str, Any]] = []
    parsed: dict[str, Any] = {}
    texts: dict[str, str] = {}
    errors = 0
    for line in raw_ndjson.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        cid = row.get("custom_id") or ""
        res = row.get("result") or {}
        if res.get("type") != "succeeded":
            errors += 1
            continue
        msg = res.get("message") or {}
        if msg.get("usage"):
            usages.append(msg["usage"])
        txt = "\n".join(str(b.get("text") or "") for b in (msg.get("content") or []) if b.get("type") == "text").strip()
        texts[cid] = txt
        parsed[cid] = _parse_json_from_text(txt)

    actual_usd = round(sum(ac.actual_cost(model, u, batch=True) for u in usages), 6)
    summary_usage = {
        k: sum(int(u.get(k) or 0) for u in usages)
        for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    }
    if record_spend:
        ac.record_batch_burn(model, "batch_burn", f"batch_job_{job.lower()}", actual_usd, usage=summary_usage, note=f"Job {job}", now=now)
        (results_dir() / f"job_{job.lower()}_raw.ndjson").write_text(raw_ndjson, encoding="utf-8")

    applied = 0
    if job == "A":
        from engine import free_lead_sourcing as fls
        deals_changed = 0
        for cid, obj in parsed.items():
            if not isinstance(obj, dict) or cid not in meta:
                continue
            p = meta[cid]
            st_norm = deal_ledger.normalize_street(p.get("street") or "") if hasattr(deal_ledger, "normalize_street") else re.sub(r"[^a-z0-9]", "", str(p.get("street") or "").lower())
            zp = str(p.get("zip") or "")[:5]
            payload = {**obj, "as_of": now.isoformat(), "source": "anthropic_batch_job_a", "hud": p.get("hud") or {}}
            with contextlib.suppress(Exception):
                fls._store(f"batch_uw:v1:{fls._na().normalize_street(p.get('street'))}|{zp}", payload, now)
            applied += 1
        with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
            for cid, obj in parsed.items():
                if not isinstance(obj, dict) or cid not in meta:
                    continue
                did = meta[cid].get("deal_id")
                if did and did in doc["deals"]:
                    d = doc["deals"][did]
                    uw = d.setdefault("underwriting", {})
                    if not uw.get("arv") and obj.get("arv"):
                        uw.update({
                            "arv": obj.get("arv"),
                            "rehab": obj.get("rehab_estimate"),
                            "rehab_tier": obj.get("rehab_tier"),
                            "flip_max": obj.get("max_offer_70"),
                            "classification": obj.get("classification"),
                            "uw_source": "anthropic_batch_job_a",
                            "as_of": now.isoformat(),
                        })
                        if meta[cid].get("hud") and not uw.get("hud"):
                            uw["hud"] = {"level": "zip", "rents": meta[cid]["hud"]}
                        deals_changed += 1
        return {"job": job, "actual_usd": actual_usd, "cached_uw": applied, "deals_updated": deals_changed, "errors": errors}

    if job == "B":
        drafts: list[dict[str, Any]] = []
        pg_surfaced: list[str] = []
        with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
            for cid, obj in parsed.items():
                if not isinstance(obj, dict) or cid not in meta:
                    continue
                did = meta[cid]["deal_id"]
                d = doc["deals"].get(did)
                if not d:
                    continue
                d["motivation_score"] = obj.get("motivation_score")
                d["opus_audit"] = {"ev_tier": obj.get("ev_tier"), "action": obj.get("recommended_next_action"),
                                   "rationale": obj.get("rationale"), "audited_at": now.isoformat()}
                if obj.get("portfolio_gold") or deal_ledger.is_portfolio_gold(str(d.get("last_said") or "")):
                    d["portfolio_gold"] = True
                    d["priority"] = 0
                    tags = d.setdefault("tags", [])
                    if "PORTFOLIO_GOLD" not in tags:
                        tags.append("PORTFOLIO_GOLD")
                    pg_surfaced.append(f"{d.get('street')} ({d.get('state')})")
                if obj.get("draft_reply"):
                    drafts.append({
                        "deal_id": did, "street": d.get("street"), "state": d.get("state"),
                        "motivation_score": int(obj.get("motivation_score") or 0),
                        "ev_tier": obj.get("ev_tier"), "action": obj.get("recommended_next_action"),
                        "suggested_price": obj.get("suggested_price"), "draft_reply": obj.get("draft_reply"),
                        "rationale": obj.get("rationale"),
                    })
                applied += 1
        drafts.sort(key=lambda r: (0 if r["ev_tier"] == "A" else 1 if r["ev_tier"] == "B" else 2, -r["motivation_score"]))
        top30 = drafts[:30]
        desk_state.atomic(results_dir() / "job_b_revival_drafts.json", json.dumps({
            "generated_at": now.isoformat(), "portfolio_gold": pg_surfaced, "top_30": top30,
        }, ensure_ascii=False, indent=1) + "\n")
        if pg_surfaced:
            with contextlib.suppress(Exception):
                from engine import desk_alerts
                desk_alerts.emit("PORTFOLIO-GOLD", f"Batch Opus Audit surfaced {len(pg_surfaced)} PORTFOLIO_GOLD deals",
                                 "Deals:\n- " + "\n- ".join(pg_surfaced[:25]))
        return {"job": job, "actual_usd": actual_usd, "audited": applied, "top_drafts": len(top30), "portfolio_gold": pg_surfaced, "errors": errors}

    if job == "C":
        vb_path = ROOT / "state" / "verified_buyers.json"
        with desk_state.edit(vb_path, {"buyers": []}) as doc:
            buyers = doc.get("buyers") if isinstance(doc, dict) else []
            for cid, arr in parsed.items():
                if not isinstance(arr, list):
                    continue
                for row in arr:
                    if not isinstance(row, dict):
                        continue
                    pos = row.get("idx")
                    if isinstance(pos, int) and 0 <= pos < len(buyers):
                        buyers[pos]["buyer_segment"] = row.get("buyer_segment")
                        if row.get("inferred_zips"):
                            buyers[pos]["inferred_zips"] = row["inferred_zips"]
                        buyers[pos]["strategy_fit"] = row.get("strategy_fit")
                        if row.get("estimated_price_ceiling"):
                            buyers[pos]["estimated_price_ceiling"] = row["estimated_price_ceiling"]
                        buyers[pos]["classified_at"] = now.isoformat()
                        applied += 1
        return {"job": job, "actual_usd": actual_usd, "buyers_classified": applied, "errors": errors}

    if job == "D":
        pb_dir = ROOT / "prompt_playbooks"
        pb_dir.mkdir(parents=True, exist_ok=True)
        email_md = redact_transcript(texts.get("job_d_fewshots_email") or "")
        sms_md = redact_transcript(texts.get("job_d_fewshots_sms") or "")
        if email_md or sms_md:
            (pb_dir / "closing_fewshots.md").write_text(
                "# Closing Few-Shots Playbook (Opus Distilled — Strictly Redacted)\n\n"
                "## Email Closing Pairs (1-15)\n\n" + email_md + "\n\n## SMS & Dispo Closing Pairs (16-30)\n\n" + sms_md + "\n",
                encoding="utf-8",
            )
        golden_cases: list[dict[str, Any]] = []
        for cid in ("job_d_golden_1", "job_d_golden_2"):
            arr = parsed.get(cid)
            if isinstance(arr, list):
                golden_cases.extend(c for c in arr if isinstance(c, dict))
        if golden_cases:
            (ROOT / "scripts" / "replay_golden_v77.json").write_text(json.dumps(golden_cases, indent=2), encoding="utf-8")
        return {"job": job, "actual_usd": actual_usd, "fewshots_written": bool(email_md or sms_md), "golden_cases": len(golden_cases), "errors": errors}

    return {"job": job, "actual_usd": actual_usd, "errors": errors}


def run_batches(jobs: list[str], *, submit: bool, poll_only: bool = False) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    st = desk_state.read(status_path(), {"batches": {}})
    if not poll_only:
        plan = preflight_plan(jobs)
        for j, jinfo in plan["jobs"].items():
            (batches_dir() / f"job_{j.lower()}_requests.jsonl").write_text(
                "\n".join(json.dumps(r) for r in jinfo["reqs"]), encoding="utf-8"
            )
        summary = {k: v for k, v in plan.items() if k != "jobs"}
        summary["jobs"] = {j: plan["jobs"][j]["est"] for j in jobs}
        if not submit:
            return {"dry_run": True, "preflight": summary}
        key = ac.api_key()
        for j in jobs:
            reqs = plan["jobs"][j]["reqs"]
            if not reqs:
                continue
            resp = _http_json("POST", BATCHES_URL, key, {"requests": reqs}, timeout=90.0)
            st["batches"][j] = {
                "id": resp["id"],
                "submitted_at": now.isoformat(),
                "meta": plan["jobs"][j]["meta"],
                "est": plan["jobs"][j]["est"],
                "status": resp.get("processing_status"),
            }
            desk_state.atomic(status_path(), json.dumps(st, ensure_ascii=False, indent=1) + "\n")

    key = ac.api_key()
    ingested: dict[str, Any] = {}
    pending = {j: info for j, info in st.get("batches", {}).items() if j in jobs and not info.get("ingested_at")}
    while pending:
        for j in list(pending):
            bid = pending[j]["id"]
            info = _http_json("GET", f"{BATCHES_URL}/{bid}", key, timeout=30.0)
            st["batches"][j]["status"] = info.get("processing_status")
            if info.get("processing_status") == "ended":
                rurl = info.get("results_url")
                raw_ndjson = _http_json("GET", rurl, key, timeout=120.0) if rurl else ""
                ing = ingest_results(j, raw_ndjson, pending[j].get("meta") or {}, datetime.now(timezone.utc))
                st["batches"][j]["ingested_at"] = datetime.now(timezone.utc).isoformat()
                st["batches"][j]["ingest"] = ing
                desk_state.atomic(status_path(), json.dumps(st, ensure_ascii=False, indent=1) + "\n")
                ingested[j] = ing
                pending.pop(j)
        if pending:
            time.sleep(10)
    return {"dry_run": False, "ingested": ingested, "cycle_after": ac.cycle_report()}


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    ap = argparse.ArgumentParser(description="Run 4 capped Anthropic Batch API credit-burn jobs")
    ap.add_argument("--dry-run", action="store_true", help="Run pre-flight cost estimate & write JSONLs without submitting")
    ap.add_argument("--submit", action="store_true", help="Verify pre-flight caps ($30 hard cap), submit batches, poll & ingest")
    ap.add_argument("--poll-only", action="store_true", help="Poll previously submitted batches in state/batch_burn_status.json and ingest")
    ap.add_argument("--salvage-ingest", action="store_true", help="Re-parse already-downloaded raw NDJSON outputs without re-submitting or double-billing")
    ap.add_argument("--jobs", default="A,B,C,D", help="Comma-separated jobs among A,B,C,D")
    args = ap.parse_args(argv)
    jobs = [j.strip().upper() for j in args.jobs.split(",") if j.strip().upper() in JOB_CAPS]
    if not jobs:
        raise SystemExit("No valid jobs selected")
    if args.salvage_ingest:
        st = desk_state.read(status_path(), {"batches": {}})
        now = datetime.now(timezone.utc)
        salvaged = {}
        for j in jobs:
            rp = results_dir() / f"job_{j.lower()}_raw.ndjson"
            if rp.exists():
                salvaged[j] = ingest_results(j, rp.read_text(encoding="utf-8"), (st.get("batches", {}).get(j) or {}).get("meta") or {}, now, record_spend=False)
        print(json.dumps({"salvage_ingest": True, "ingested": salvaged}, indent=2))
        return 0
    out = run_batches(jobs, submit=bool(args.submit), poll_only=bool(args.poll_only))
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
