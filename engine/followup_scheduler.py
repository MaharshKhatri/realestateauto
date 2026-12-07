"""Age, original message and current listing evidence gate every follow-up."""
from datetime import timedelta, timezone

from engine.auto_negotiator import _na
from engine import telemetry

CADENCE = ((3,2),(7,3),(14,4))
OPENERS = (None, "", "cold", "cold_opener", "touch1")
STAGES = {"touch2": 2, "touch3": 3, "touch4": 4}
MIN_SPACING = timedelta(hours=48)


def _mid(value):
    return str(value or "").strip().strip("<>").lower()


class FollowupHistory:
    """Index send evidence once per scheduling pass, including legacy thread links and uncertain SMTP submissions."""

    def __init__(self, state, intents=()):
        self.na = _na()
        self.marks = state.get("touch2_sent") or {}
        rows = list(state.get("sends", ()))
        for intent in intents:
            if intent.get("followup") and intent["status"] != "CONFIRMED_FAILED":
                rows.append({**intent["followup"], "message_id": intent["rfc_message_id"],
                             "timestamp": intent["created_at_utc"],
                             "status": "sent" if intent["status"] == "CONFIRMED_SENT" else "sending"})
        self.parents = {}
        for row in rows:
            parent = row.get("touch2_of") or row.get("in_reply_to")
            if parent and row.get("message_id"):
                self.parents[_mid(row["message_id"])] = _mid(parent)
        self.records = {}
        for row in rows:
            if row.get("track") == "partner" or row.get("status") not in ("sent", "sent_by_other", "sending", "ambiguous"):
                continue
            if row.get("kind") not in OPENERS and row.get("kind") not in STAGES:
                continue
            for key in self.keys(row):
                self.records.setdefault(key, []).append(row)

    def keys(self, row):
        root = _mid(row.get("touch2_of") or row.get("in_reply_to") or row.get("message_id"))
        seen = set()
        while root in self.parents and root not in seen:
            seen.add(root)
            root = self.parents[root]
        street = self.na.normalize_street(row.get("street") or row.get("street_key"))
        return [(kind, key) for kind, key in (("message", root), ("thread", row.get("thread_id")),
                ("lead", row.get("lead_id")), ("property", row.get("canonical_property_id")), ("street", street)) if key]

    def hold_reason(self, item, now, stage):
        cutoff = now.astimezone(timezone.utc) - MIN_SPACING
        timestamps = []
        for kind, key in self.keys(item):
            if kind in ("property", "street") and self.marks.get(key):
                if stage == 2:
                    return "this follow-up was already sent"
                timestamps.append(self.marks[key])
            for row in self.records.get((kind, key), ()):
                if kind == "street" and telemetry.different_property(item, row):
                    continue
                if STAGES.get(row.get("kind"), 1) >= stage or (stage == 2 and (row.get("touch2_sent_at") or row.get("touch2_sent"))):
                    return "this follow-up or a later touch was already sent"
                if row["status"] in ("sending", "ambiguous"):
                    return "a previous send is still unconfirmed"
                timestamps.append(row.get("timestamp"))
                if row.get("touch2_sent_at"):
                    timestamps.append(row["touch2_sent_at"])
        for value in timestamps:
            at = self.na.parse_iso(value)
            if at is None or at.astimezone(timezone.utc) > cutoff:
                return "follow-ups require 48 hours since the last send"
        return None


def next_item(state, queue, indexes, accounts, now):
    na = _na()
    if na.touch2_paused(now):
        return None
    sources = {}
    for q in queue:
        if str(q.get("tier") or q.get("lead_tier") or "").upper() in ("A", "B", "TIER A", "TIER B"):
            sources.setdefault(na.normalize_street(q.get("street")), []).append(q)
    if not sources:
        return None
    available = {a.id:a for a in accounts}
    rows = state.get("sends", [])
    history = FollowupHistory(state)
    inbound = {}
    for rec in rows:
        mid, account = rec.get("message_id"), na.rec_account(rec)
        q = next((source for source in sources.get(na.normalize_street(rec.get("street")), ())
                  if not telemetry.different_property(rec, source) and
                  (not source.get("to") or na.normalize_counterparty(source["to"]) == na.normalize_counterparty(rec.get("to")))), None)
        if not q or not mid or rec.get("kind") not in OPENERS or rec.get("track") == "partner" or rec.get("status") != "sent" or account not in available:
            continue
        at = na.parse_iso(rec.get("timestamp"))
        if not at or q.get("held") or q.get("hand_only") or q.get("freshness_hold") or na.suppression_reason(rec["to"], now):
            continue
        age = (now.astimezone(timezone.utc) - at.astimezone(timezone.utc)).days
        eligible = [(day,n) for day,n in CADENCE if age >= day]
        if not eligible or age > 21:
            continue
        _, n = eligible[-1]
        if na.followup_recipient_skipped(state, rec) or na.recipient_skip(state, q.get("id") or q.get("street_key")):
            continue
        if (n == 2 and rec.get("touch2_sent")) or history.hold_reason(rec, now, n):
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
        bump = na.touch2_item(rec, q, stage=n)
        bump.update(id=f"touch{n}-{mid}", email_verdict=q.get("email_verdict"))
        return bump, available[account]
    return None
