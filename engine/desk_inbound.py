"""Tie a real inbound message to one deal before it can change or release anything."""
import re

from engine import anthropic_client as ac, bandit_optimizer, deal_ledger as ledger, desk_state, dispo_research
from engine.auto_negotiator import core_text
from engine import media_analyzer
from engine.outreach_policy import clean

FUNDING = re.compile(r"\b(?:I|we) (?:will|can confirm we will|confirm I will) (?:fund|cover|pay|provide) (?:the |all )?(?:buyer.?s? |full )?(?:EMD|earnest money|non-refundable assignment deposit)\b", re.I)
BID = re.compile(r"\b(?:we|I) (?:commit to|agree to (?:buy|pay)|will buy (?:it )?for)\s*\$([\d,]+)(k?)\b", re.I)


def triage(message, subject, now):
    """One Haiku pass for a matched inbound. Only literal evidence can update the ledger."""
    if not ac.api_key():
        return {}
    facts = ("occupancy", "photos_available", "systems_condition", "price_floor", "walkthrough_access", "title_issues")
    schema = {"type":"object", "additionalProperties":False,
              "properties":{"intent":{"type":"string","enum":["deal_reply","opt_out","unrelated","unclear"]},
                            "quote":{"type":"string"},
                            "facts":{"type":"object","properties":{k:{"type":"string"} for k in facts},
                                     "required":list(facts),"additionalProperties":False}}, "required":["intent","quote","facts"]}
    try:
        result = ac.call(dispo_research.model_for("fast"), system=ac.SANDBOX_RULE +
            "\nClassify this reply, do not draft or send. A property or ZIP exclusion is not an opt-out. "
            "For opt_out quote the explicit request to stop contacting them. For facts return short exact quotes "
            "from their message, or empty strings. Rent is not a sale price.",
            messages=[{"role":"user","content":ac.untrusted("subject and reply",subject+"\n"+message[:9000])}],
            schema=schema, group="negotiator", job="inbound_triage", max_tokens=450, retries=0, timeout=15, now=now)
    except (ac.ApiError, OSError, ValueError):
        return {}
    data = result.data if isinstance(result.data, dict) else {}
    quote = str(data.get("quote") or "")
    return {"intent":data.get("intent"), "quote":quote if quote and quote in message else "",
            "facts":{k:v for k,v in (data.get("facts") or {}).items() if k in facts and isinstance(v,str)
                     and len(v.strip()) >= 3 and v in message}}


def envelope(m):
    return {"mailbox":m.mailbox,"subject":m.subject,"message_id":m.message_id,"in_reply_to":m.in_reply_to,
            "references":list(m.references),"sender":m.sender,"cc":list(getattr(m,"cc",[]))}


def match(rec, msg, deals):
    if rec.get("ambiguous"):
        return None
    refs = {msg.message_id,msg.in_reply_to,*msg.references}
    hits = [key for key,d in deals.items() if any(a.get("message_id") in refs and a["to"] == msg.sender and
            a.get("mailbox") == msg.mailbox for a in d.get("actions",{}).values())
            or d.get("buyers", {}).get(msg.sender, {}).get("terms_sent_id") in refs - {"", None}]
    if len(hits) == 1:
        return hits[0]
    if rec.get("track") != "partner" and rec.get("street") and rec.get("state"):
        return ledger.identifier(rec["street"],rec["state"])
    return None


def observe(inb, rec, history, now, *, triaged=None):
    deals = ledger.doc()["deals"]
    key = match(rec,inb,deals)
    if not key:
        return False
    role = "buyer" if rec.get("track") == "partner" else "seller"
    if key not in deals:
        fields = {k:rec[k] for k in ("city","market","zip","county_fips","ask","dom","sqft","beds","rehab","agent_phone","agent_name","brokerage","broker_name","mls_id","mls_number","listing_id","listing_url","source_url","photo_urls","photos","audit","comps","arv","arv_verified","rehab_all_in") if rec.get(k) is not None}
        ledger.upsert(rec["street"],rec["state"],now,**fields)
    core = clean(core_text(inb.text))
    if inb.message_id in deals.get(key, {}).get("observed", {}):
        return False
    texts = [core_text(m.text) for m in sorted(history, key=lambda m:m.date)
             if not m.own and m.sender == inb.sender]
    extra = media_analyzer.inspect(key, inb, now)
    with desk_state.edit(ledger.path(), {"deals":{}}) as doc:
        d = doc["deals"][key]
        if role == "seller":
            for name, quote in (triaged or {}).get("facts", {}).items():
                if name in ("price_floor", "title_issues"):
                    d["facts"].update(ledger.facts(quote))  # preserve numeric, rent and negation guards
                else:
                    d["facts"][name] = quote
            for value in texts:
                d["facts"].update(ledger.facts(value))
            for record in extra:
                d.setdefault("media", {})[record["file"]] = {**record, "message_id": inb.message_id}
                # Seller-authored message facts take precedence over media extraction.
                for name, value in record.get("facts", {}).items():
                    d["facts"].setdefault(name, value)
                if record.get("type") in media_analyzer.IMAGES:
                    d["facts"]["photos_available"] = True
        d.setdefault("attribution_root",rec.get("message_id") or inb.thread_root)
        ledger.apply_message(d,who=inb.sender,role=role,text=core,message_id=inb.message_id,now=inb.date,thread=envelope(inb),queue_buyer_reply=False)
        if role == "buyer":
            if extra:
                d.setdefault("buyer_media", {}).setdefault(inb.sender, {})[inb.message_id] = extra
            b = d["buyers"].get(inb.sender,{})
            if b.get("qualified") and b.get("anti_circumvention_confirmed") and not re.search(r"\b(if|unless|not|can't|cannot|maybe)\b|\?",core,re.I):
                if FUNDING.search(core):
                    b["funding_evidence_id"] = inb.message_id
                bid = BID.search(core)
                if bid:
                    b["committed_price"] = int(bid[1].replace(",","")) * (1000 if bid[2] else 1)
        actions = [a for a in d.get("actions", {}).values() if a["trigger"] == inb.message_id]
    if d.get("agent_phone"):
        from engine import sms_transport
        sms_transport.bind(d["agent_phone"],key,"seller",d.get("agent_email",""))
    root = rec.get("message_id") or inb.thread_root
    bandit_optimizer.log("replied",d,root,inb.message_id,now)
    if role == "seller" and ledger.facts(core).get("price_floor"):
        bandit_optimizer.log("floor",d,root,inb.message_id,now)
    if any(a["kind"]=="booking_confirmed" for a in actions):
        bandit_optimizer.log("walkthrough",d,root,inb.message_id,now)
    if role=="buyer" and d["buyers"].get(inb.sender,{}).get("confirmation_message_id")==inb.message_id:
        bandit_optimizer.log("buyer_match",d,root,inb.message_id,now)
    if role == "buyer":
        return bool(d.get("buyers", {}).get(inb.sender, {}).get("withdrawn"))
    return d.get("stage") == "DEAD"
