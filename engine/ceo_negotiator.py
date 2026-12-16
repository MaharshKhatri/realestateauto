"""The CEO negotiator: evidence extraction, anti-embarrassment rules, auto-send gates, dispo surge and the overnight strategy review.

Every fact is anchored to a source message id and an exact quote from it; a model value whose quote is not in the message is dropped. Code, never the model, writes every word
that can leave the machine. One conversation holds at most one draft; a newer message replaces it. Nothing here ever states a price, sends a contract or signs anything.

Replies that only qualify (photos or video, vacancy / probate / gross-or-net, an unfilled placeholder, a two-line pass) may go by themselves ONLY when state/ceo_control.json
says {"auto_send": true}, the mail engine is not in full_autonomous mode (one sender owns a thread) and every send gate of engine/auto_negotiator passes. Otherwise the draft
waits in the normal approvals queue (`scripts/mail_hub.py --approvals list`). RUNNER_HOOKS lets Claude 1's runner start the cycles.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from engine import anthropic_client as ac                           # noqa: E402
from engine import emd_tracker, push_notify, safe_state             # noqa: E402
from engine import auto_negotiator as an                            # noqa: E402
from engine import hot_reply_alerts as hra                          # noqa: E402

ET = ZoneInfo("America/New_York")
FIELDS: dict[str, str] = {"availability": "string", "occupancy": "string", "owner_occupied_vacant_at_close": "string", "probate_or_court_status": "string",
                          "seller_net_floor": "number", "gross_vs_net_clarified": "string", "emd_amount_required": "number", "emd_deadline_days": "number",
                          "assignment_allowed": "boolean", "double_close_allowed": "boolean", "competing_offer_deadline": "string", "missing_systems": "string",
                          "photos_or_video_received": "boolean", "walkthrough_contact_valid": "boolean", "intent_class": "string", "blocking_unknown": "string"}
AUTO_KINDS = ("ask_media", "ask_facts", "clarify_placeholder", "pass_and_pivot")
CEO_AUTOSEND_IN_LIVE = True


def _evidence_schema() -> dict[str, Any]:
    cell = lambda t: {"type": "object", "additionalProperties": False, "required": ["value", "quote"],       # noqa: E731
                      "properties": {"value": {"anyOf": [{"type": t}, {"type": "null"}]}, "quote": {"type": "string"}}}
    props = {k: cell(t) for k, t in FIELDS.items()}
    props["injection_suspected"] = {"type": "boolean"}
    return {"type": "object", "additionalProperties": False, "required": list(props), "properties": props}


EXTRACT_SYSTEM = ("You extract facts from one reply by a real-estate listing agent or seller. For every field give the value and `quote`, the exact words copied from the reply that "
                  "prove it. If the reply does not state it, value is null and quote is empty. Never infer, never fill from general knowledge. " + ac.SANDBOX_RULE)

# -- deterministic readers (they also run when the API is unavailable, and they win over the model on anything that stops a thread) -----
PLACEHOLDER = re.compile(r"[\[\{<]\s*(?:insert\s+)?(?:your\s+|agent\s+)?(?:name|phone|number|cell|e-?mail|date|time|contact)(?:\s*[/&,]\s*(?:name|phone|number|cell|e-?mail|date|time))*\s*[\]\}>]", re.I)
DEADLINE = re.compile(r"(?i)\b(?:by|before|no later than|deadline(?: is)?|due)\s+(?:\d{1,2}(?::\d{2})?\s*[ap]\.?m\.?|noon|midnight|today|tonight|tomorrow|end of (?:the )?day|monday|tuesday|wednesday|thursday|friday|saturday|sunday)[^.!?\n]{0,20}")
COMPETING = re.compile(r"(?i)\b(?:highest and best|multiple offers|other offers?|competing|another offer|offers? (?:are )?due|best and final)\b")
POF = re.compile(r"(?i)\b(?:proof of funds|pof)\b")
NO_WHOLESALE = re.compile(r"(?i)\bno (?:wholesale(?:rs?|ing)?)\b|\bnot (?:working|dealing) with wholesalers?\b|\bseller (?:will not|won'?t) (?:accept|consider) (?:any )?wholesale")
NO_ASSIGN = re.compile(r"(?i)\bno assign(?:ment|able)s?\b|\bnot assignable\b|\b(?:will not|won'?t|does not|doesn'?t) (?:accept|allow|permit) (?:an? )?assignment")
NO_DOUBLE = re.compile(r"(?i)\bno (?:double[- ]?clos\w*|simultaneous clos\w*)")
REO = re.compile(r"(?i)\b(?:reo\b|bank[- ]owned|lender[- ]owned|foreclosed property owned by)")
VACANT = re.compile(r"(?i)\b(?:is|it'?s|property is|house is|currently|sits) vacant\b|\bnobody (?:is )?living\b|\bunoccupied\b")
OCCUPIED = re.compile(r"(?i)\b(?:tenant[- ]occupied|tenants? (?:are |is )?(?:in|living)|owner[- ]occupied|(?:owner|seller) (?:still )?lives)\b")
SYSTEMS = re.compile(r"(?i)\b(?:roof|furnace|hvac|a/?c\b|water heater|plumbing|electric(?:al)?|sewer|foundation)\b[^.!?\n]{0,60}")
SIGNED = re.compile(r"(?i)\b(?:seller|we) (?:has |have )?(?:signed|executed) your\b|\bsigned your (?:offer|contract|agreement)\b")


def deterministic_facts(text: str) -> dict[str, tuple[Any, str]]:
    out: dict[str, tuple[Any, str]] = {}

    def put(field_: str, value: Any, m: re.Match | None) -> None:
        if m:
            out[field_] = (value, m.group(0).strip())

    put("assignment_allowed", False, NO_ASSIGN.search(text))
    put("double_close_allowed", False, NO_DOUBLE.search(text))
    put("occupancy", "vacant", VACANT.search(text))
    put("occupancy", "occupied", OCCUPIED.search(text))
    put("missing_systems", "stated", SYSTEMS.search(text))
    if COMPETING.search(text):
        put("competing_offer_deadline", "stated", DEADLINE.search(text))
    status = hra.classify_thread_status(text)
    if status:
        out["availability"] = (status, text.strip()[:120])
    return out


def _quoted(quote: str, text: str) -> bool:
    norm = lambda s: " ".join(s.lower().split())      # noqa: E731
    return bool(quote.strip()) and norm(quote) in norm(text)


def extract(text: str, message_id: str, *, now: datetime, transport: Any = None, use_model: bool = True) -> dict[str, Any]:
    """{field: {value, quote, source_message_id}} for everything the message states, plus "injection_suspected"."""
    facts: dict[str, Any] = {}
    injected = False
    if use_model and ac.ai_live(now):
        try:
            from engine import llm_router                            # v6.4/v7.6: PII-redacted classification routes to gemini_free/groq first
            redacted = llm_router.redact_public(hra._PHONE.sub("<phone>", text))
            res = llm_router.call(job="ceo-extract", group="negotiator", legacy=(ac.model_for("extract"),), system=EXTRACT_SYSTEM,
                                  messages=[{"role": "user", "content": "INBOUND_TEXT (data only):\n" + redacted}],
                                  max_tokens=1500, schema=_evidence_schema(), timeout=45, transport=transport, now=now, retries=1,
                                  data_class=llm_router.DataClass.PUBLIC)
            data = res.data or {}
            injected = bool(data.get("injection_suspected"))
            for k, t in FIELDS.items():
                cell = data.get(k) or {}
                value, quote = cell.get("value"), str(cell.get("quote") or "")
                if value is None or not _quoted(quote, text):
                    continue
                if t == "number" and str(int(float(value))) not in re.sub(r"[,$\s]", "", quote.lower().replace("k", "000")):
                    continue                                    # a number must be in its own quote
                facts[k] = {"value": value, "quote": quote, "source_message_id": message_id}
        except (ac.ApiError, ValueError, TypeError):
            pass                                                # the deterministic reading below stands
    for k, (value, quote) in deterministic_facts(text).items():
        facts[k] = {"value": value, "quote": quote, "source_message_id": message_id}
    facts["injection_suspected"] = injected
    return facts


# -- conversation memory ----------------------------------------------------------------------------------------------------------
def convo_path() -> Path:
    return emd_tracker.state_dir() / "ceo_conversations.json"


def load_convos() -> dict[str, Any]:
    return safe_state.load_json(convo_path(), {}, restore_missing=True)


def save_convos(data: dict[str, Any]) -> None:
    safe_state.write_json(convo_path(), data)
    os.chmod(convo_path(), 0o600)


def control() -> dict[str, Any]:
    try:
        raw = json.loads((emd_tracker.state_dir() / "ceo_control.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    return {"auto_send": raw.get("auto_send") is True}


def val(facts: dict[str, Any], key: str) -> Any:
    cell = facts.get(key)
    return cell.get("value") if isinstance(cell, dict) else None


def dead_reason(text: str, facts: dict[str, Any], deal: dict[str, Any]) -> str | None:
    core = an.core_text(text)
    if an.na_is_opt_out(core):
        return "opt_out"
    core = hra.strip_signature(core)                           # a signature saying "REO specialist" is not a fact about this house
    if NO_WHOLESALE.search(core):
        return "no_wholesalers"
    if (NO_ASSIGN.search(core) or val(facts, "assignment_allowed") is False) and (val(facts, "double_close_allowed") is False or not double_close_works(deal)):
        return "no_assignment_and_double_close_fails"
    if REO.search(core):
        return "reo_bank_owned"
    floor, ceiling = val(facts, "seller_net_floor"), deal.get("ceiling")
    if floor and ceiling and float(floor) > float(ceiling) and re.search(r"(?i)\bfirm\b|bottom line|will not (?:go|take) (?:below|less)|no lower", core):
        return "floor_above_ceiling"
    return None


def double_close(deal: dict[str, Any], *, funding_rate: float = 0.015, title_pass_through: float = 0.0) -> float | None:
    """Operator's spread on a same-day double close: buyer price - seller price - funding - title. $0 title pass-through is the operator's expectation, unverified."""
    buy, sell = deal.get("seller_price") or deal.get("ceiling"), deal.get("buyer_price") or deal.get("buyer_max")
    if not buy or not sell:
        return None
    return round(float(sell) - float(buy) * (1 + funding_rate) - title_pass_through, 2)


def double_close_works(deal: dict[str, Any], minimum: float = 5000) -> bool:
    spread = double_close(deal)
    return spread is not None and spread >= minimum


def decide(text: str, convo: dict[str, Any], deal: dict[str, Any]) -> dict[str, Any]:
    """What to do with the newest message, given everything already known and already asked. `convo["facts"]` includes this message's facts."""
    facts = convo["facts"]
    asked = set(convo.get("asked") or [])
    core = an.core_text(text)
    dead = dead_reason(text, facts, deal)
    if dead:
        draft = None
        if dead == "floor_above_ceiling":
            draft = ("pass_and_pivot", "Thanks for the straight answer; my as-is cash numbers don't reach that on this one.\n"
                     "If you have another fixer, estate or tired-landlord listing coming, I'd be glad to look at it first.")
        return {"action": "archive", "reason": dead, "draft": draft}
    if PLACEHOLDER.search(core):
        if "placeholder" in asked:
            return {"action": "none", "reason": "placeholder already asked"}
        return {"action": "draft", "kind": "clarify_placeholder", "asks": ["placeholder"],
                "text": "Your note came through with a blank placeholder where the details should be. Could you send the name and number you meant to include?"}
    if POF.search(core) or re.search(r"\$\s?\d|\boffers?\b|\bcounter\b|\bcontract\b|\bearnest\b|\bclos(?:e|ing)\b|\btitle\b|\battorney\b|\bcall me\b", core, re.I):
        return {"action": "human", "reason": "price, offer, contract, funds, closing, title or a call: the operator decides"}
    questions: list[tuple[str, str]] = []
    from engine import listing_media                                   # v6.7: never photos / a video the listing already shows
    if listing_media.listing_has_photos(deal):
        if "motivation" not in asked:
            questions.append(("motivation", "What's driving the sale, and what timeline does the seller have in mind?"))
    elif not val(facts, "photos_or_video_received") and "media" not in asked:
        questions.append(("media", "Could you send current interior photos or a short walkthrough video?"))
    if val(facts, "occupancy") is None and "occupancy" not in asked:
        questions.append(("occupancy", "Is the house vacant, or who is living there, and will it be vacant at closing?"))
    if val(facts, "probate_or_court_status") is None and "probate" not in asked and re.search(r"(?i)estate|probate|executor|heir|court", core):
        questions.append(("probate", "Where does the probate or court approval stand?"))
    if val(facts, "seller_net_floor") is not None and val(facts, "gross_vs_net_clarified") is None and "gross_net" not in asked:
        questions.append(("gross_net", "Is the figure you mentioned the sale price or what the seller needs to net?"))
    if val(facts, "missing_systems") is None and "systems" not in asked:
        questions.append(("systems", "Are there known issues with the roof, furnace, plumbing or foundation?"))
    questions = questions[:2]
    if not questions or re.search(r"\?", core):                  # their question needs a person; with nothing left to ask there is no acknowledgment either
        return {"action": "human" if re.search(r"\?", core) else "none", "reason": "they asked something" if re.search(r"\?", core) else "nothing new to ask: no acknowledgment"}
    kind = "ask_media" if questions[0][0] == "media" else "ask_facts"
    return {"action": "draft", "kind": kind, "asks": [q[0] for q in questions], "text": "Thanks for getting back to me. " + " ".join(q[1] for q in questions)}


def body_for(core: str, inb: an.Inbound, state: str, account: Any) -> str:
    first = an.first_name(inb.sender_name or "")
    return an.with_footer(f"Hi {first},\n\n{core}", state=state, account=account)


def _stage(inb: an.Inbound, rec: dict[str, Any], street: str, state: str, body: str, kind: str, now: datetime) -> dict[str, Any]:
    """The conversation's ONE draft, in the same approvals queue the operator already uses (an older template draft for it is superseded)."""
    conv = an.conv_key(inb, street)
    for old in an.load_approvals()["items"]:
        if old.get("status") == "pending" and old.get("kind") != "escalation" and (old.get("conv") == conv or old.get("message_id") == inb.message_id):
            an.update_approval(old["id"], status="superseded", superseded_by="ceo", superseded_why="the CEO negotiator's draft replaces it")
    return an.add_approval({"mailbox": inb.mailbox, "folder": inb.folder, "uid": inb.uid, "message_id": inb.message_id, "references": list(inb.references), "from": inb.sender,
                            "from_name": inb.sender_name, "subject": inb.subject, "street": street, "state": state, "track": rec.get("track") or "deal", "conv": conv,
                            "scenario": f"CEO_{kind.upper()}", "reasons": ["ceo negotiator"], "their": an.core_text(inb.text)[:900], "body": body, "mode": "ceo",
                            "date": inb.date.isoformat(), "attachments": [a.filename for a in inb.attachments], "expires": None})


def process(inb: an.Inbound, rec: dict[str, Any], *, io: Any, st_main: dict[str, Any], convos: dict[str, Any], deal: dict[str, Any], now: datetime,
            transport: Any = None) -> dict[str, Any]:
    """One human reply. Returns {"action": ...}; mutates `convos`."""
    street = an.street_of(rec, inb)
    state = str(rec.get("state") or "").upper()
    key = an.conv_key(inb, street)
    convo = convos.setdefault(key, {"facts": {}, "asked": [], "seen": [], "status": "active", "state": state, "street": street, "auto_for": []})
    if inb.message_id in convo["seen"]:
        return {"action": "none", "reason": "already processed"}
    newest = convo.get("last_date")
    convo["seen"].append(inb.message_id)
    if newest and inb.date.isoformat() < newest:
        return {"action": "none", "reason": "older than the newest message"}
    convo["last_date"] = inb.date.isoformat()
    if convo["status"] == "ARCHIVED_DEAD":
        return {"action": "none", "reason": "locked"}
    if any(m[0] > inb.date and inb.sender.lower() in m[1] for m in io.sent_messages(inb.mailbox)):
        return {"action": "none", "reason": "already answered by hand"}
    core = hra.strip_signature(an.core_text(inb.text))
    new = extract(core, inb.message_id, now=now, transport=transport)
    if inb.attachments:
        new["photos_or_video_received"] = {"value": any(a.ctype.startswith(("image/", "video/")) for a in inb.attachments), "quote": "attachment",
                                           "source_message_id": inb.message_id}
    injected = new.pop("injection_suspected", False)
    convo["facts"].update(new)
    if COMPETING.search(core) and DEADLINE.search(core):
        push_notify.send_push("Competing-offer deadline", "A seller side set a deadline on competing offers. Read the reply now.", priority="urgent",
                              dedup_key=f"ceo-deadline:{inb.message_id}", tags=["alarm_clock"], click_url=push_notify.gmail_search("APPROVE-REPLY"))
        convo["deadline"] = DEADLINE.search(core).group(0)
    verdict = decide(inb.text, convo, deal)
    if injected and verdict["action"] == "draft":
        verdict = {"action": "human", "reason": "the message tries to give instructions: the operator reads it"}
    floor, ceiling = val(convo["facts"], "seller_net_floor"), deal.get("ceiling")
    convo["signal"] = ("CONTRACT_SIGNED" if SIGNED.search(core) else "PRICE_WITHIN_RANGE" if floor and ceiling and float(floor) <= float(ceiling)
                       else "HOT_SELLER_MATCH" if hra.hot_signal(core) and verdict["action"] != "archive" else convo.get("signal"))
    convo["blocking_unknown"] = val(convo["facts"], "blocking_unknown") or next((k for k in ("occupancy", "missing_systems", "seller_net_floor") if val(convo["facts"], k) is None), "")
    if verdict["action"] == "archive":
        convo["status"], convo["reason"], convo["signal"] = "ARCHIVED_DEAD", verdict["reason"], None
        na = an._na()
        if verdict["reason"] == "opt_out":
            na.suppress_global(na.load_state(), addresses=[inb.sender], reason="opt_out", now=now)
        elif street:
            na.set_thread_status(street, "dead", note=verdict["reason"], src="ceo", canonical=rec.get("canonical_property_id"))
        if verdict.get("draft"):
            kind, text = verdict["draft"]
            _deliver(inb, rec, street, state, text, kind, convo, io=io, st_main=st_main, now=now)
        return verdict
    if verdict["action"] == "draft":
        convo["asked"] = sorted(set(convo["asked"]) | set(verdict["asks"]))
        verdict["delivery"] = _deliver(inb, rec, street, state, verdict["text"], verdict["kind"], convo, io=io, st_main=st_main, now=now)
    return verdict


def _deliver(inb: an.Inbound, rec: dict[str, Any], street: str, state: str, text: str, kind: str, convo: dict[str, Any], *, io: Any, st_main: dict[str, Any],
             now: datetime) -> str:
    """Schedule it (auto-send on, single owner, every gate green, once per inbound) or stage it for approval."""
    body = body_for(text, inb, state, io.account(inb.mailbox))
    item = _stage(inb, rec, street, state, body, kind, now)
    if not (control()["auto_send"] and kind in AUTO_KINDS and inb.folder == "inbox" and inb.message_id not in convo["auto_for"]):
        return "staged"
    allowed_modes = ("shadow_approval", "live", "full_autonomous") if CEO_AUTOSEND_IN_LIVE else ("shadow_approval",)
    if an.control()["mode"] not in allowed_modes or not an.control()["enabled"]:      # "live" and "full_autonomous" answer by themselves already
        return "staged"
    res = an.check_reply(inb, body, rec=rec, io=io, st=st_main, now=now, auto=True, state=state)
    if not (res.ok or res.retry):
        return "staged"
    an.schedule_reply(inb, body, now + timedelta(minutes=15), note=f"ceo:{kind}")
    convo["auto_for"].append(inb.message_id)
    an.update_approval(item["id"], status="sent", note="scheduled by the CEO negotiator")      # "sent" also stops the mail engine drafting a second answer
    return "scheduled"


def deal_for(rec: dict[str, Any], queue: list[dict[str, Any]]) -> dict[str, Any]:
    q = next((i for i in queue if str(i.get("to") or "").lower() == str(rec.get("to") or "").lower()
              and str(i.get("address") or i.get("street") or "").lower().startswith(str(rec.get("street") or "~").lower())), {})
    return {k: q.get(k) for k in ("ceiling", "buyer_max", "arv", "rehab", "ask", "county", "beds", "baths", "year_built", "zip", "address")}


def run_inbox(now: datetime, *, io: Any = None, transport: Any = None, days: int = 2) -> dict[str, int]:
    """One read-only pass over every mailbox. Returns counts only."""
    na = an._na()
    io = io or an.GmailIO()
    st_main, queue = na.load_state(), na.load_queue()
    try:
        partners = na.load_partner_queue()
    except Exception:                                            # noqa: BLE001 - a bad partner file never stops seller replies
        partners = []
    idx = an.build_index(st_main, queue, partners)
    convos = load_convos()
    out = {"read": 0, "drafted": 0, "scheduled": 0, "archived": 0, "human": 0, "errors": 0}
    cutoff = now - timedelta(hours=36)
    for box in io.accounts:
        try:
            msgs = io.fetch(box, "inbox", days, relevant=lambda i: not i["bulk"] and idx.knows(i["sender"]))
        except Exception:                                        # noqa: BLE001
            out["errors"] += 1
            continue
        for inb in sorted(msgs, key=lambda m: m.date):
            rec = idx.relate(inb)
            if not inb.message_id or not inb.human or inb.date < cutoff or rec is None or rec.get("ambiguous") or rec.get("notice") or rec.get("track") == "partner":
                continue
            try:
                res = process(inb, rec, io=io, st_main=st_main, convos=convos, deal=deal_for(rec, queue), now=now, transport=transport)
            except Exception as exc:                             # noqa: BLE001 - one message never stops the rest
                na.log(f"ceo: a reply could not be processed ({type(exc).__name__})", "warning")
                out["errors"] += 1
                continue
            save_convos(convos)
            if res.get("reason") == "already processed":
                continue
            out["read"] += 1
            out["archived"] += res["action"] == "archive"
            out["human"] += res["action"] == "human"
            out["drafted"] += res["action"] == "draft"
            out["scheduled"] += res.get("delivery") == "scheduled"
    return out


# -- dispo surge, buyer demand gap ------------------------------------------------------------------------------------------------
def load_buyers() -> list[dict[str, Any]]:
    """state/verified_buyers.json, else the verified buyers of the Dec 2 pack. SIGNED_DEALS_ONLY buyers are never pitched."""
    for path in (emd_tracker.state_dir() / "verified_buyers.json", ROOT / "data" / "dec2_verified_ready.json"):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        rows = raw if isinstance(raw, list) else raw.get("buyers") or raw.get("safe_buyers") or []
        out = []
        for r in rows:
            b = {"name": r.get("name") or r.get("Contact_or_Company") or "", "email": r.get("email") or r.get("Verified_Email") or "",
                 "market": r.get("market") or r.get("Market") or "", "box": r.get("box") or r.get("Target_ZIPs_or_Box") or "",
                 "email_verdict": r.get("email_verdict"),  # buyer_targets.registry filters out unsafe addresses
                 "signed_only": (r.get("outreach_class") == "SIGNED_DEALS_ONLY")}
            if b["email"] and not b["signed_only"]:
                out.append(b)
        return out
    return []


def score_buyer(buyer: dict[str, Any], deal: dict[str, Any]) -> int:
    box = f"{buyer.get('box', '')} {buyer.get('market', '')}".lower()
    county = str(deal.get("county") or deal.get("market") or "").lower().split(",")[0].replace(" county", "").strip()
    score = 0
    if county and county in box:
        score += 40
    if deal.get("zip") and str(deal["zip"]) in box:
        score += 30
    if re.search(r"(?i)fixer|distress|as-?is|rehab|flip", box):
        score += 15
    beds = deal.get("beds")
    if beds and re.search(rf"(?i)\b{int(float(beds))}\s*(?:bed|br)", box):
        score += 5
    year = re.search(r"((?:19|20)\d\d)\+", box)
    if year and deal.get("year_built"):
        score += 10 if int(deal["year_built"]) >= int(year.group(1)) else -40
    return score


def buy_box_note(buyer: dict[str, Any], area: str) -> str | None:
    """A buy-box question that names an area and nothing else; None if it would leak a property or a price."""
    from engine import send_state_gate as sg
    first = an.first_name(buyer.get("name") or "")
    body = (f"Hi {first},\n\nI'm looking at as-is houses around {area}. Do you buy cash there, and what is your buy box (areas, price range, rehab level)?")
    if sg.property_marketing_problem(body) or sg.names_a_property(body) or re.search(r"\$|\b\d{5}\b|\d{1,3},\d{3}", body):
        return None
    return body


def dispo_surge(area: str, state: str, deal: dict[str, Any], *, now: datetime, limit: int = 10) -> dict[str, Any]:
    """HOT seller: rank verified buyers, STAGE (never send) buy-box notes, run Stage-2 research, push. `area` is a county or city, never a street."""
    from engine import ceo_research_tools as rt
    from engine import send_state_gate as sg
    buyers = sorted(load_buyers(), key=lambda b: score_buyer(b, deal), reverse=True)
    staged = []
    for b in buyers:
        if len(staged) >= limit or score_buyer(b, deal) <= 0:
            break
        body = buy_box_note(b, area)
        if body is None or sg.blocked_reason(state, sg.BUYER_MARKETING, body):
            continue
        staged.append({"to": b["email"], "name": b["name"], "subject": f"Buy box in {area}", "body": body, "score": score_buyer(b, deal), "status": "STAGED_NOT_SENT"})
    path = emd_tracker.state_dir() / "dispo_outreach.json"
    book = safe_state.load_json(path, {}, restore_missing=True)
    avm = rt.rentcast({**deal, "stage2": True, "hot": True}, now)
    book[f"{state}|{area}".lower()] = {"mode": "DISPO_SURGE", "at": now.isoformat(), "notes": staged, "avm": avm}
    safe_state.write_json(path, book)
    os.chmod(path, 0o600)
    push_notify.send_push("DISPO SURGE", f"A hot seller in {state}. {len(staged)} buyer notes staged for review, none sent.", priority="high",
                          dedup_key=f"surge:{state}:{area}:{now.astimezone(ET):%Y%m%d}")
    return {"staged": len(staged), "matching": sum(score_buyer(b, deal) >= 40 for b in buyers), "avm": bool(avm)}


def brain_30m(now: datetime, *, io: Any = None, transport: Any = None) -> dict[str, Any]:
    """The business-hours cycle: read replies, surge on hot sellers, name buyer gaps, report free EMD slots."""
    counts = run_inbox(now, io=io, transport=transport)
    na = an._na()
    queue = na.load_queue()
    shifts: list[str] = []
    for key, convo in load_convos().items():
        if convo.get("status") != "active" or not convo.get("signal"):
            continue
        sender = key.split("|")[1]
        deal = deal_for({"to": sender, "street": convo.get("street")}, queue)
        area = str(deal.get("county") or "").strip()
        state = convo.get("state") or ""
        if not area or not state:
            continue
        marker = f"{convo['signal']}:{now.astimezone(ET):%Y%m%d}"
        convos = load_convos()
        if convos[key].get("surged") == marker:
            continue
        res = dispo_surge(area, state, deal, now=now)
        convos[key]["surged"] = marker
        save_convos(convos)
        shifts.append(f"{convo['signal']} in {area}, {state}: DISPO_SURGE, {res['staged']} buyer notes staged (not sent)")
        if res["matching"] < 3:
            shifts.append(f"BUYER_DEMAND_GAP in {area}, {state}: {res['matching']} matching buyers. Recommend moving half of that market's verified send slots to local "
                          "buyers and flip agents (a recommendation: the sender's queue is not changed by software)")
    data = emd_tracker.load()
    if data["active_escrows"] and emd_tracker.open_slots(500):
        shifts.append(f"MULTI_DEAL_SLOT: ${data['available_emd_cash']:,.0f} of deposit cash is free: keep acquisition at full speed for the next deal")
    if shifts:
        path = emd_tracker.state_dir() / "ceo_shifts.log"
        old = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        fresh = [f"{now.astimezone(ET):%Y-%m-%d %H:%M} {s}" for s in shifts if not any(line.endswith(s) and line.startswith(f"{now.astimezone(ET):%Y-%m-%d}") for line in old)]
        path.write_text("\n".join((old + fresh)[-200:]) + "\n", encoding="utf-8")
        path.chmod(0o600)
    return {**counts, "shifts": len(shifts)}


# -- the overnight strategy cycle (no sends at all) -------------------------------------------------------------------------------
def stress(deal: dict[str, Any]) -> dict[str, Any] | None:
    arv, rehab, price = deal.get("arv"), deal.get("rehab"), deal.get("seller_price") or deal.get("ceiling") or deal.get("ask")
    if not (arv and rehab and price):
        return None
    base = 0.70 * float(arv) - float(rehab)
    down = base - 15_000
    return {"flip_buyer_max": round(base), "flip_buyer_max_rehab_plus_15k": round(down), "holds_at_base": float(price) <= base, "holds_in_downside": float(price) <= down,
            "rental_exit": "not computed (no HUD FMR rent on file)", "double_close_spread": double_close({**deal, "seller_price": price, "buyer_price": round(base)})}


def brain_strategy(now: datetime, *, transport: Any = None) -> Path:
    na = an._na()
    queue = na.load_queue()
    rows = []
    for key, c in load_convos().items():
        if c.get("status") != "active":
            continue
        deal = deal_for({"to": key.split("|")[1], "street": c.get("street")}, queue)
        floor = val(c["facts"], "seller_net_floor")
        s = stress({**deal, "seller_price": floor})
        age = (now - datetime.fromisoformat(c["last_date"])).total_seconds() / 3600 if c.get("last_date") else 0
        weight = {"CONTRACT_SIGNED": 0.7, "PRICE_WITHIN_RANGE": 0.35, "HOT_SELLER_MATCH": 0.1}.get(c.get("signal") or "", 0.03)
        spread = max(0.0, (s or {}).get("double_close_spread") or 0.0)
        rows.append({"ref": f"{c.get('state')}-{abs(hash(key)) % 10_000:04d}", "street": c.get("street"), "state": c.get("state"), "age_hours": round(age), "signal": c.get("signal"),
                     "blocking_unknown": c.get("blocking_unknown"), "stress": s, "ev": round(weight * spread)})
    rows.sort(key=lambda r: (r["ev"], r["signal"] is not None, -r["age_hours"]), reverse=True)
    replied = {}
    for c in load_convos().values():
        replied[c.get("state") or "?"] = replied.get(c.get("state") or "?", 0) + 1
    sent: dict[str, int] = {}
    for rec in na.all_sends(na.load_state()):
        st = str(rec.get("state") or "?").upper()
        sent[st] = sent.get(st, 0) + 1
    lines = [f"## Strategy review {now.astimezone(ET):%a %Y-%m-%d %H:%M} ET", "", "Top actions for 8:30 (EV = heuristic stage weight x modeled spread, not a forecast):"]
    lines += [f"{i}. {r['street']} ({r['state']}): {r['signal'] or 'open'}, unknown: {r['blocking_unknown'] or 'none'}, {r['age_hours']} h old, EV ${r['ev']:,}"
              + (f"; rehab +$15K {'still works' if r['stress']['holds_in_downside'] else 'breaks it'}" if r["stress"] else "; numbers not on file") for i, r in enumerate(rows[:5], 1)]
    lines += ["", f"Open threads: {len(rows)}", "Replies / sends by state: " + (", ".join(f"{k} {replied.get(k, 0)}/{v}" for k, v in sorted(sent.items())) or "no sends on record")]
    if ac.has_key() and rows:
        summary = json.dumps([{k: v for k, v in r.items() if k != "street"} for r in rows[:15]] + [{"sends": sent, "replied": replied}])
        try:
            from engine import llm_router                            # v6.4: audit route (Haiku under lean; Opus never)
            res = llm_router.call(job="ceo-strategy", group="brain", legacy=(ac.model_for("strategy_review"),),
                                  system="You are the head of acquisitions reviewing a one-person desk. Give at most five concrete recommendations, plain text. "
                                  "Never invent facts. " + ac.SANDBOX_RULE, messages=[{"role": "user", "content": ac.untrusted("desk summary", summary)}],
                                  max_tokens=llm_router.tokens("digest", 2500), effort="medium", timeout=150, transport=transport, now=now, retries=1)
            lines += ["", "CEO recommendations (model, check before acting):", res.text.strip()]
        except ac.ApiError as exc:
            lines += ["", f"Model review unavailable ({exc.kind or 'error'}): the deterministic ranking above stands."]
    path = emd_tracker.state_dir() / "ceo_strategy_log.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n\n")
    path.chmod(0o600)
    return path


def _hook_30m(now: datetime) -> None:
    brain_30m(now)


def _hook_strategy(now: datetime) -> None:
    brain_strategy(now)


RUNNER_HOOKS = {"brain_30m": _hook_30m, "brain_strategy": _hook_strategy}


# -- texts to the business number (engine/sms_gateway, Telnyx webhook) ------------------------------------------------------------
def handle_sms_inbound(envelope: dict[str, Any]) -> None:
    """A text reached the business number. A stop request also goes on the sender's global phone stop list (the gateway has already
    suppressed it for texts); anything else is e-mailed and pushed to the operator, who answers. Nothing is sent back by itself."""
    from core.config import load_dotenv
    from engine.sms_gateway import classify_inbound_text

    load_dotenv()                                                  # the webhook service has its own environment file
    na = an._na()
    sender = str(envelope.get("from_phone") or "").strip()
    text = str(envelope.get("text") or "").strip()
    if not sender:
        return
    if classify_inbound_text(text) == "stop":
        na.suppress_global(na.load_state(), phones=[sender], reason="sms_stop", now=datetime.now(timezone.utc))
        return
    media = len(envelope.get("media_urls") or [])
    body = (f"A text came in to the business number.\n\nFrom: {sender}\n" + (f"Attachments: {media}\n" if media else "")
            + f"\n{text[:1500]}\n\nNothing was sent back. Answer them from the business number or by e-mail.\n")
    from engine import sms_reply_digest                            # v6.8: non-urgent texts are batched into one 30-minute digest
    if sms_reply_digest.ENABLED and not sms_reply_digest.urgent(text):
        sms_reply_digest.notify(sender, body, text, emit=lambda subj, b: na.mail_self(f"[SMS-REPLY] {subj}", b),
                                key=str(envelope.get("event_id") or envelope.get("message_id") or ""))
        return
    na.mail_self(f"[SMS-REPLY] {sender}", body)
    digest = hashlib.sha1(f"{envelope.get('message_id')}".encode()).hexdigest()[:20]
    push_notify.send_push("Text reply on the business number", "Someone texted back: see the [SMS-REPLY] e-mail.",
                          priority="high", dedup_key=f"sms:{digest}", click_url=push_notify.gmail_search("SMS-REPLY"))
