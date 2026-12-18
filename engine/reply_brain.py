"""v5.8 item 4: agent replies are written through the Claude API, then checked by hard gates (code, not the model).

`write(...)` asks Claude (Sonnet, then Haiku; the spend ledger in engine/anthropic_client applies) for the next e-mail, given the thread,
the facts on record and the deterministic draft as a guide. Whatever comes back (or the deterministic draft when there is no key, no budget
or an API error) goes through `gate`:

- greeting: "Hi <first name>," from the agent's signature, else the stored contact, else the display name, cleaned (`first_name`):
  "<<< Quinn Example >>>" -> "Quinn"; a brokerage, team, role inbox or anything that is not a person's name -> "Hi there".
- no re-asking a fact the thread already gave (engine/zero_reask).
- no walkthrough day or time unless engine/walkthroughs.py has a booked slot with a walker for the deal.
- no walkthrough ask in answer to a counter, a seller number or a condition report ("they countered at 150", "roof 20 years ... $88k"):
  those are answered (`answer_instead`).
A model draft that fails a gate is dropped for the gated deterministic draft; a deterministic draft that fails is repaired.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from typing import Any

LOGGER = logging.getLogger(__name__)
ENABLED = True                                                        # tests written before v5.8 pin it off (tests/conftest.py)

_DECOR = re.compile(r"[^A-Za-z\s,.'-]")
_TITLES = {"dr", "mr", "mrs", "ms", "miss", "mx", "sir", "madam"}
_COMPANY_WORDS = {"realty", "realtor", "realtors", "team", "group", "llc", "inc", "corp", "company", "homes", "properties", "property",
                  "brokerage", "associates", "office", "listings", "notifications", "noreply", "no-reply", "mailer", "daemon", "support",
                  "admin", "info", "sales", "services", "reception", "leads", "estate", "investments", "capital", "ventures", "agency",
                  "acquisitions", "title", "escrow", "closing", "unverified", "image", "sent"}
_ROLE_FIRST = {"associate", "associates", "broker", "brokers", "realtor", "realtors", "agent", "agents", "assistant",
               "coordinator", "advisor", "advisors", "director", "manager", "partner", "partners", "representative",
               "executive", "specialist", "consultant", "licensed", "thanks", "thank", "best", "regards", "sincerely",
               "cheers", "kind", "warm", "hello", "hi", "hey", "dear", "office", "team", "image", "sent", "unverified"}
_BRAND_FIRST = {"keller", "remax", "re", "century", "coldwell", "berkshire", "compass", "exp", "the", "real", "customer", "front", "sotheby's",
                "howard", "weichert", "redfin", "zillow", "opendoor", "offerpad"}


_FUSED_COMPANY = ("realty", "realtor", "realtors", "homes", "properties", "property", "group", "team", "invest", "investments", "capital",
                  "ventures", "estate", "estates", "brokerage", "listings", "llc", "inc")


class _NotAName:
    @staticmethod
    def search(text: str) -> bool:
        words = [w.strip(".'-").casefold() for w in str(text).split() if w.strip(".'-")]
        if not words:
            return False
        if words[0] in _BRAND_FIRST or words[0] in _ROLE_FIRST or all(w in (_COMPANY_WORDS | _ROLE_FIRST) for w in words) or any(w in _COMPANY_WORDS for w in words):
            return True
        # v7.0: a run-together brand ("Cordovarealty", "Smithhomes", "Acmeinvestments") is not a first name
        return len(words) == 1 and len(words[0]) > 7 and any(words[0].endswith(c) or words[0].startswith(c) for c in _FUSED_COMPANY)


_NOT_A_NAME = _NotAName()
_SIGNOFF = re.compile(r"^\s*(?:thanks|thank you|thx|best|best regards|regards|kind regards|warm regards|sincerely|cheers|respectfully|-+)\s*[,!.]?\s*$", re.I)

WALK_WORD = re.compile(r"\b(?:walk(?:\s*-?\s*through)?|walk it|showing|show(?:ing)? it|see (?:it|the (?:house|property))|tour|access)\b", re.I)
DAY_TIME = re.compile(r"\b(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|tomorrow|today|tonight|this (?:morning|afternoon|evening)|"
                      r"\d{1,2}(?::\d{2})?\s*(?:am|pm|a\.m\.|p\.m\.))\b", re.I)
CONDITION = re.compile(r"\b(?:roof|furnace|hvac|boiler|water heater|plumbing|electrical|foundation|basement|windows?|kitchen|bath(?:room)?s?|"
                       r"needs?|repairs?|updated|replaced|years? old|\d+\s*(?:yrs?|years))\b", re.I)
COUNTER = re.compile(r"\b(?:counter(?:ed)?|come (?:up|down) to|meet (?:at|in the middle)|best (?:they|he|she|seller) (?:can|will) do|"
                     r"seller (?:wants|needs|will take|would take|is at)|bottom line|firm at|net)\b", re.I)
MONEY = re.compile(r"\$\s?\d[\d,]*(?:\.\d+)?\s*[kK]?|\b\d{2,3}(?:[.,]\d)?\s*[kK]\b|\b\d{2,3},\d{3}\b|\bat\s+\d{2,3}\b")


# -- greeting -------------------------------------------------------------------------------------------------------------------------------
def clean_name(raw: str) -> str:
    """A person's first name from a display / signature / stored name, or "" when it isn't one."""
    text = str(raw or "").strip()
    if not text or "@" in text:
        return ""
    text = _DECOR.sub(" ", text)
    if "," in text:                                                   # "Example, Quinn" -> "Quinn Example"
        last, _, first = text.partition(",")
        if "," not in first and first.strip() and not _NOT_A_NAME.search(first):
            text = f"{first} {last}"
        elif "," in first:
            return ""
        else:
            text = last
    if _NOT_A_NAME.search(text):
        return ""
    words = [w.strip(".'-") for w in text.split() if w.strip(".'-")]
    words = [w for w in words if w.casefold().rstrip(".") not in _TITLES]
    words = list(dict.fromkeys(w for w in words))
    if not words or len(words) > 4:
        return ""
    first = words[0]
    if not re.fullmatch(r"[A-Za-z][A-Za-z'-]{1,19}", first) or len(first) < 2:
        return ""
    if first.casefold() in _own_names():                              # 2026-12-13: never greet the other side with our own name
        return ""
    return first[0].upper() + first[1:].lower() if first.isupper() or first.islower() else first


def signature_name(body: str) -> str:
    """The name signed under a sign-off line ("Thanks,\\nQuinn")."""
    lines = [line.strip() for line in str(body or "").splitlines()]
    for i, line in enumerate(lines):
        if _SIGNOFF.match(line):
            for nxt in lines[i + 1:i + 3]:
                if nxt and (name := clean_name(nxt)):
                    return name
    return ""


# v7.0 (2026-12-11 audit: "Hi there" / "Hi Cordovarealty," / "Hi C. Realty Team," to an agent who signs "William" on a line of its own)
_QUOTE_START = re.compile(r"(?im)^\s*(?:on .{0,200}wrote:|-{2,}\s*original message|from:\s|sent from my|get outlook for|_{5,})")
_NOT_A_SIGNOFF_WORD = {"yes", "no", "ok", "okay", "thanks", "thank", "sure", "great", "perfect", "hello", "hi", "hey", "regards", "best",
                       "sincerely", "cheers", "realtor", "realtors", "broker", "brokers", "agent", "agents", "associate", "associates",
                       "team", "llc", "inc", "corp", "realty", "brokerage", "properties", "property", "homes", "group", "agency",
                       "owner", "manager", "assistant", "coordinator", "advisor", "director", "partner", "acquisitions", "sent",
                       "image", "unverified", "maharsh", "khatri",
                       "mobile", "cell", "office", "phone", "email", "fax", "direct", "text", "call", "please", "sorry", "noted",
                       "done", "confirmed", "maybe", "soon", "later", "today", "tomorrow", "monday", "tuesday", "wednesday",
                       "thursday", "friday", "saturday", "sunday", "attached", "below", "above", "listing", "price", "house",
                       "home", "seller", "buyer", "cash", "offer"}


def bare_signature_name(body: str) -> str:
    """A first name signed on a line of its own at the end of their own words, with no sign-off line above it ("Yes that will be fine.\n
    William"). Only a short line of one or two capitalized words that clean_name accepts and that is not an ordinary word; "" otherwise."""
    text = str(body or "")
    m = _QUOTE_START.search(text)
    if m:
        text = text[:m.start()]
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) < 2:
        return ""
    for line in reversed(lines[-3:]):
        words = line.rstrip(".,!").split()
        if not 1 <= len(words) <= 2 or not all(re.fullmatch(r"[A-Z][a-z'-]{1,19}\.?", w) for w in words):
            continue
        if any(w.casefold().rstrip(".") in _NOT_A_SIGNOFF_WORD for w in words):
            continue
        if name := clean_name(line.rstrip(".,!")):
            return name
    return ""


def thread_first_name(texts: Any = (), *, stored: str = "", display: str = "") -> str:
    """The person's first name from a thread, newest message first: a signature under a sign-off, else a bare signed name, then the stored
    contact, then the display name. Every candidate passes clean_name (never a brokerage, team or role inbox)."""
    own = _own_names()
    for text in reversed([str(t or "") for t in (texts or ())]):
        if (name := signature_name(text) or bare_signature_name(text)) and name.casefold() not in own:
            return name
    for name in (clean_name(stored), clean_name(display)):
        if name and name.casefold() not in own:
            return name
    return ""


def _own_names() -> set[str]:
    """The operator's own name words (2026-12-11: a reply went out as "Hi Maharsh," because our own sign-off, quoted in the agent's
    message, was read as their signature). Never a greeting for someone else."""
    try:
        from engine import human_copy
        op = human_copy.operator()
        words = " ".join(str(op.get(k) or "") for k in ("name", "first_name", "full_name"))
    except Exception:                                                     # noqa: BLE001
        words = ""
    return {w.casefold() for w in re.findall(r"[A-Za-z]+", words + " Maharsh Khatri") if len(w) > 1}


def first_name(*, display: str = "", signature_body: str = "", stored: str = "") -> str:
    """Signature first, then the stored contact, then the display name; "" when none is a person's name.
    2026-12-13 ("Hi Maharsh," to an agent who signed "Mark"): only their own words count as a signature. The quoted history below
    ("From: ... Sent: ...", "On ... wrote:", an Outlook rule) holds our own "Thanks,\nMaharsh"; and clean_name never returns our own name."""
    own_words = str(signature_body or "")
    if m := _QUOTE_START.search(own_words):
        own_words = own_words[:m.start()]
    return (signature_name(own_words) or bare_signature_name(own_words) or clean_name(stored) or clean_name(display))


def greeting(name: str) -> str:
    return f"Hi {name}," if name else "Hi there,"


def fix_greeting(body: str, name: str) -> str:
    """Replace whatever greeting the draft has with the clean one."""
    lines = str(body or "").split("\n")
    if lines and re.match(r"^\s*(?:hi|hello|hey|dear|good (?:morning|afternoon|evening))\b", lines[0], re.I):
        lines[0] = greeting(name)
        return "\n".join(lines)
    return greeting(name) + "\n\n" + str(body or "").lstrip()


# -- the hard gates ------------------------------------------------------------------------------------------------------------------------
def _sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+|\n+", str(text or "")) if s.strip()]


def booked_walker(deal: dict[str, Any], now: datetime) -> bool:
    from engine import walkthroughs
    try:
        row = walkthroughs.get(str(deal.get("id") or "")) if deal.get("id") else None
    except Exception:                                                 # noqa: BLE001 - unreadable = no walker
        return False
    if not row or not row.get("walker") or not row.get("slot"):
        return False
    try:
        return datetime.fromisoformat(row["slot"]) > now
    except ValueError:
        return False


_VIDEO = re.compile(r"\b(?:video|facetime|virtual|zoom)\b", re.I)


def offers_walk_time(body: str) -> bool:
    """An in-person walkthrough day or time (a video walk time needs no walker)."""
    return any(WALK_WORD.search(s) and DAY_TIME.search(s) and not _VIDEO.search(s) for s in _sentences(body))


def asks_walkthrough(body: str) -> bool:
    return any("?" in s and WALK_WORD.search(s) for s in _sentences(body))


def needs_an_answer(inbound: str) -> str:
    """"counter" / "number" / "condition" when the inbound must be answered, not met with a walkthrough ask."""
    from engine import deal_ledger
    text = str(inbound or "")
    if COUNTER.search(text) and MONEY.search(text):
        return "counter"
    if deal_ledger.seller_number(text) or MONEY.search(text):
        return "number"
    if CONDITION.search(text):
        return "condition"
    return ""


def answer_instead(kind: str, deal: dict[str, Any]) -> str:
    from engine import deal_ledger
    if kind in ("counter", "number"):
        return ("Thanks for the number. I'm running it against the repairs and my buyer numbers now, "
                "and I'll come back to you with my answer in writing.")
    if (deal.get("facts") or {}).get("price_floor"):
        return "Thanks, that helps with the repair budget. I'll factor it in and come back to you with my answer in writing."
    return "Thanks, that helps with the repair budget. " + deal_ledger.BUYER_FIRST_NET_ASK


def problems(body: str, *, inbound: str, history_in: list[str], facts: dict[str, Any], deal: dict[str, Any], now: datetime) -> list[str]:
    from engine import zero_reask
    out = []
    if re.match(r"^\s*hi\s*[<>\"'(\[{*#]", body, re.I) or re.search(r"\bHi\s+<", body):
        out.append("decorated_greeting")
    if (fact := zero_reask.reask(body, [*history_in, inbound], facts, zero_reask.listing_text(deal))):
        out.append("reasks:" + fact)
    if offers_walk_time(body) and not booked_walker(deal, now):
        out.append("walk_time_without_walker")
    from engine import walkthrough_policy
    if walkthrough_policy.live_words(body):                     # v6.2c-2: never a live walkthrough / FaceTime: the recorded-video line instead
        out.append("live_walkthrough")
    if asks_walkthrough(body) and needs_an_answer(inbound):
        out.append("walkthrough_ask_instead_of_answer")
    from engine import listing_media                            # v6.7: never photos / a video the listing already shows
    if listing_media.asks_for_media(body) and listing_media.listing_has_photos(deal, facts):
        out.append("asks_for_photos_already_online")
    from engine import fact_ledger                              # v8.2
    out += fact_ledger.problems(body, deal)
    return out


def gate(body: str, *, inbound: str, history_in: list[str] | None = None, facts: dict[str, Any] | None = None,
         deal: dict[str, Any] | None = None, now: datetime, name: str = "") -> tuple[str, list[str]]:
    """-> (repaired body, what was repaired). The greeting is always rewritten; failing sentences are replaced by an answer."""
    deal, facts, history_in = deal or {}, facts or {}, history_in or []
    body = fix_greeting(body, name)
    found = problems(body, inbound=inbound, history_in=history_in, facts=facts, deal=deal, now=now)
    if not found or found == ["decorated_greeting"]:
        return body, found
    head, _, rest = body.partition("\n")
    keep = []
    for s in _sentences(rest):
        one = problems(s, inbound=inbound, history_in=history_in, facts=facts, deal=deal, now=now)
        if not one:
            keep.append(s)
    kind = needs_an_answer(inbound)
    if kind and not any(re.search(r"\b(?:number|repair|answer)\b", s, re.I) for s in keep):
        keep.append(answer_instead(kind, deal))
    if not keep:
        from engine import walkthroughs
        from engine import listing_media                        # v6.7: no video ask when the listing already shows photos
        keep.append(listing_media.online_line(facts.keys() if isinstance(facts, dict) else ())
                    if listing_media.listing_has_photos(deal, facts) else walkthroughs.VIDEO_ASK)
    return head + "\n\n" + " ".join(k.strip() for k in keep), found


# -- the Claude draft ------------------------------------------------------------------------------------------------------------------------
SCHEMA = {"type": "object", "properties": {"body": {"type": "string"}}, "required": ["body"], "additionalProperties": False}
INSTRUCTIONS = (
    "Write the next e-mail from Maharsh Khatri, an unrepresented investor buying as a principal (not a licensed agent), to the listing "
    "agent. Answer their direct question in Sentence 1, keep the whole reply to 2-4 crisp human sentences, and end every warm reply "
    "with ONE easy 5-second question to keep them replying. Never ask for a fact the thread already gave. Never propose a walkthrough "
    "day or time. If they invite an offer and the guide draft has a number, present that offer cleanly instead of stalling on seller "
    "net. When a seller is firm near asking price and cash doesn't work, ask once before passing whether they'd consider seller "
    "financing, taking over existing terms, or a retail novation closer to ask. When they give a number or a counter, acknowledge it and say you'll come back in writing; never answer a number with a "
    "walkthrough question. No dollar figure unless the guide draft has it. Never claim funds, a partner, a lender, a license, or "
    "'calling you now'. Never ask for anything the listing already shows: when facts_on_record.photos_online is true, never ask for "
    "photos, pictures or a video; ask what the listing doesn't answer instead (the seller's motivation and timeline, what the seller "
    "needs to net, roof / furnace / water heater age, foundation, plumbing or electrical issues, occupancy or tenants, any offers "
    "so far). No em-dashes, no markdown, no raw JSON prose, no sign-off block. Return JSON {\"body\": ...} without the greeting.")


ATTRIBUTION_V80 = True


def _source_name(res: Any, default: str = "model") -> str:
    if res is None:
        return default
    provider = str(getattr(res, "provider", "") or "")
    model = str(getattr(res, "model", "") or "").lower()
    if provider == "anthropic":
        return next((n for n in ("haiku", "sonnet", "opus") if n in model), "anthropic")
    if provider == "gemini_paid" or "gemini" in model:
        return "gemini_paid"
    return provider or default


def draft(*, inbound: str, history: list[dict[str, str]], facts: dict[str, Any], guide: str, now: datetime,
          deal: dict[str, Any] | None = None, name: str = "", return_source: bool = False) -> Any:
    """The model draft (no greeting), or "" when the API is unavailable or refuses. v6.4: through engine/llm_router (a routine message gets the
    vetted template, $0; else Haiku first), lean context (the last 3 messages, 400 tokens, one cached system block)."""
    from engine import anthropic_client as ac, llm_router, reply_templates
    deal = deal or {}
    intent = reply_templates.detect(inbound, scenario=str(deal.get("scenario") or "")) if reply_templates.ENABLED else None
    tpl_facts = {"state": deal.get("state"), "first": name, "deal": deal, "facts": facts,
                 "history_in": [r.get("text") or r.get("body") or "" for r in history if r.get("from") == "them" or r.get("direction") == "in"] + [inbound],
                 "zip": deal.get("zip"), "city": deal.get("city"), "text": inbound}
    if intent and reply_templates.match(intent, tpl_facts) is not None:
        try:
            res = llm_router.call(job="reply_brain", group="negotiator", system="", messages=[{"role": "user", "content": "template"}], max_tokens=1,
                                  template=(intent, tpl_facts), now=now)
            out_txt = reply_templates.core_of(res.text, deal.get("state"))
            return (out_txt, "template") if return_source else out_txt
        except Exception as exc:                                       # noqa: BLE001 - 2026-12-11: a refused template fell to a 1-token model
            LOGGER.info("reply_brain template step failed: %s %s", type(exc).__name__, getattr(exc, "kind", ""))   # call that crashed every pass
            return ("", "rules") if return_source else ""
    if not ac.api_key().startswith("sk-ant-"):
        return ("", "rules") if return_source else ""
    from engine import listing_media
    facts = {**facts, "photos_online": listing_media.listing_has_photos(deal, facts)} if listing_media.ENABLED else facts
    from engine import fact_ledger
    ledger_facts = {"fact_ledger": fact_ledger.build(deal)} if fact_ledger.ENABLED else {}     # v8.2: what is known / already sent
    payload = json.dumps({"latest_inbound": inbound, "thread": llm_router.history_window(history, 8), "facts_on_record": facts, "guide_draft": guide,
                          **ledger_facts}, default=str)[:12_000]
    try:
        res = llm_router.call(job="reply_brain", group="negotiator", system=llm_router.system_block(ac.SANDBOX_RULE + "\n" + INSTRUCTIONS + (" " + fact_ledger.RULES if ledger_facts else "")),
                              messages=[{"role": "user", "content": ac.untrusted("thread", payload, cap=len(payload))}],
                              max_tokens=llm_router.tokens("reply", 500), schema=SCHEMA, timeout=25, retries=0, now=now,
                              allow_provider_fallbacks=False, deal=deal, legacy=(ac.SONNET, ac.HAIKU))
        out_txt = str((res.data or {}).get("body") or "").strip()
        src = (_source_name(res, "sonnet") if ATTRIBUTION_V80 else "model") if out_txt else "rules"
        return (out_txt, src) if return_source else out_txt
    except Exception as exc:                                           # noqa: BLE001 - any API problem: the gated deterministic draft
        LOGGER.info("reply_brain draft failed: %s %s", type(exc).__name__, getattr(exc, "kind", ""))
    return ("", "rules") if return_source else ""


def write(*, guide: str, inbound: str, history: list[dict[str, str]] | None = None, facts: dict[str, Any] | None = None,
          deal: dict[str, Any] | None = None, now: datetime, name: str, use_model: bool = True) -> tuple[str, str, list[str]]:
    """-> (body, source "sonnet"|"haiku"|"opus"|"gemini_paid"|"template"|"rules", what the gates repaired)."""
    history = history or []
    history_in = [r.get("text") or r.get("body") or "" for r in history if r.get("from") == "them" or r.get("direction") == "in"]
    guide_core = guide.split("\n\n", 1)[1] if re.match(r"^\s*(?:hi|hello|hey|dear)\b", guide, re.I) and "\n\n" in guide else guide
    if use_model:
        text, model_src = draft(inbound=inbound, history=history, facts=facts or {}, guide=guide_core, now=now, deal=deal, name=name, return_source=True)
    else:
        text, model_src = "", "rules"
    from engine import human_copy as _hc, reply_templates
    text = _hc.unwrap_json_body(text) if text else ""
    if text and (_hc.contains_raw_json(text) or _hc._CALLING_NOW_RE.search(text)):
        text = ""
    allowed_money = {m.replace(" ", "") for m in MONEY.findall(guide_core)} | ({m.replace(" ", "") for m in MONEY.findall(reply_templates.EMD_TEXT)}
                                                                               if reply_templates.EMD_TEXT in text else set())
    if text and {m.replace(" ", "") for m in MONEY.findall(text)} - allowed_money:
        text = ""                                                     # the model may not introduce a number
    if text:
        body, fixed = gate(text, inbound=inbound, history_in=history_in, facts=facts, deal=deal, now=now, name=name)
        if [f for f in fixed if f != "decorated_greeting"] == []:
            final_src = model_src if model_src == "template" else ((model_src or "sonnet") if ATTRIBUTION_V80 else "model")
            return body, final_src, fixed
    body, fixed = gate(guide_core, inbound=inbound, history_in=history_in, facts=facts, deal=deal, now=now, name=name)
    return body, "rules", fixed
