"""Collect unsolicited property opportunities for review without authorizing a send."""
import hashlib
import re
from engine import desk_state
from engine.deal_controls import timely, WITHDRAWN

MARKET = re.compile(r"\b(Columbus|Detroit|Birmingham|Memphis)\b", re.I)
STREET = re.compile(r"\b\d{1,6} +(?:[A-Za-z0-9.'-]+ +){1,5}(?:street|st|avenue|ave|road|rd|blvd|drive|dr|lane|ln|court|ct|way|place|pl)\b", re.I)
OPPORTUNITY = re.compile(r"\b(?:seller leads?|off.market|assignable|asking price|new listing|price reduced|for sale|as.is|joint venture|JV)\b", re.I)
EXCLUDE = re.compile(r"\b(?:unsubscribe|remove me|stop|do not contact|sold|pending|under contract|withdrawn|not available|wire instructions)\b", re.I)


def stage(inb, now, *, blocked):
    if (inb.folder != "inbox" or not inb.human or inb.own or inb.voice or not inb.message_id or not inb.sender
            or inb.sender.lower().endswith(".edu") or not timely(inb.date.isoformat(), now, 72)):
        return False
    text = inb.subject + " " + re.split(r"(?im)^\s*(?:On .+wrote:|From:|>|--\s*$)", inb.text[:4000])[0]
    market = MARKET.search(text)
    if not market or not OPPORTUNITY.search(text) or EXCLUDE.search(text) or WITHDRAWN.search(text) or blocked(inb.sender):
        return False
    street = STREET.search(text)
    label = street.group(0) if street else ""
    identity = market[0].lower() + ":" + (re.sub(r"[^a-z0-9]", "", label.lower()) or inb.sender.lower())
    key = hashlib.sha256(identity.encode()).hexdigest()
    path = desk_state.directory() / "inbound_research.json"
    with desk_state.edit(path, {}) as rows:
        prior = rows.get(key)
        if prior and (prior["message_id"] == inb.message_id or prior.get("status") != "review"
                      or prior["timestamp"] >= inb.date.timestamp()):
            return False
        rows[key] = dict(status="review", market=market[0].title(), street_hint=label, message_id=inb.message_id,
                         mailbox=inb.mailbox, timestamp=inb.date.timestamp(), eligible=False,
                         kind="property" if label else "source", needs="verify listing, authority, contact and economics")
    return True
