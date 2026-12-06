"""Age, original message and current listing evidence gate every follow-up."""
from engine.auto_negotiator import _na

CADENCE = ((3,2),(7,3),(14,4))


def next_item(state, queue, indexes, accounts, now):
    na = _na()
    if na.touch2_paused(now):
        return None
    sources = {na.normalize_street(q.get("street")):q for q in queue
               if str(q.get("tier") or q.get("lead_tier") or "").upper() in ("A","B","TIER A","TIER B")}
    if not sources:
        return None
    available = {a.id:a for a in accounts}
    rows = state.get("sends", [])
    inbound = {}
    for rec in rows:
        mid, account = rec.get("message_id"), na.rec_account(rec)
        q = sources.get(na.normalize_street(rec.get("street")))
        if not q or not mid or rec.get("kind") or rec.get("track") == "partner" or rec.get("status") != "sent" or account not in available:
            continue
        at = na.parse_iso(rec.get("timestamp"))
        if not at or q.get("held") or q.get("hand_only") or q.get("freshness_hold") or na.suppression_reason(rec["to"], now):
            continue
        touches = {r.get("kind") for r in rows if r.get("touch2_of") == mid and r.get("status") in ("sent","sending","ambiguous")}
        age = (now-at).days
        eligible = [(day,n) for day,n in CADENCE if age >= day]
        if not eligible or age > 21:
            continue
        _, n = eligible[-1]
        if "touch"+str(n) in touches or rec.get("touch2_sent") and n == 2:
            continue
        status = (na.status_for(rec) or {}).get("status")
        if status in ("pending","under_contract","sold","dead","off_market","replied") or any(r.get("kind") == "reply" and r.get("to") == rec["to"] for r in rows):
            continue
        if account not in inbound:
            try:
                inbound[account] = na.inbound_messages(available[account],now,days=22)
            except Exception:
                inbound[account] = None
        if inbound[account] is None or na.responded(rec,inbound[account], {a.user.lower() for a in accounts}):
            continue
        if na.operator_engaged(rec,indexes.get(account),na.our_message_ids(state)):
            continue
        bump = na.touch2_item(rec,q)
        if n > 2:
            footer = bump["body"].partition("\n\nThanks,")[2]
            text = "Is the seller still considering an as-is sale?" if n == 3 else "I'll close my file for now. If the seller's plans change, you're welcome to reply here."
            bump["body"] = "Hi there,\n\n"+text+"\n\nThanks,"+footer
        bump.update(id=f"touch{n}-{mid}", kind=f"touch{n}", email_verdict=q.get("email_verdict"))
        return bump, available[account]
    return None
