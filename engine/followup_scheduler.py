"""Age, original message and current listing evidence gate every follow-up."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta, timezone

from engine.auto_negotiator import _na
from engine import conversation
from engine import mailbox_pool, outreach_policy, telemetry

UNANSWERED_FOLLOWUP_CAP_PER_ACCOUNT = 15
LOOKBACK = timedelta(days=14)
CADENCE = ((timedelta(hours=48), 2), (timedelta(days=5), 3))
OPENERS = (None, "", "cold", "cold_opener", "touch1", "dispo")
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
            if row.get("status") not in ("sent", "sent_by_other", "sending", "ambiguous"):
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

    def matching(self, item):
        for kind, key in self.keys(item):
            for row in self.records.get((kind, key), ()):
                if kind != "street" or not telemetry.different_property(item, row):
                    yield row

    def has_touch2(self, item):
        return (any(self.marks.get(key) for kind, key in self.keys(item) if kind in ("street", "property"))
                or any(row.get("kind") == "touch2" or row.get("touch2_sent_at") or row.get("touch2_sent")
                       for row in self.matching(item)))

    def message_ids(self, item):
        return {row["message_id"] for row in self.matching(item) if row.get("message_id")}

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



def used_today(state, now, account):
    na = _na()
    return sum(
        1 for row in na.all_sends(state)
        if row.get("kind") in STAGES and na.rec_account(row) == account
        and row["_ts"].astimezone(na.ET).date() == now.astimezone(na.ET).date()
        and (na._is_sent_status(str(row.get("status") or ""))
             or str(row.get("status") or "").startswith("bounced"))
    ) + sum(
        1 for row in state.get("sends", ())
        if row.get("kind") in STAGES and na.rec_account(row) == account
        and row.get("status") == "sending"
        and (at := na.parse_iso(row.get("timestamp"))) is not None
        and at.astimezone(na.ET).date() == now.astimezone(na.ET).date()
    )


def next_item(state, queue, indexes, accounts, now, *, inbox=None):
    na = _na()
    if na.touch2_paused(now):
        return None
    available = {a.id: a for a in accounts if a.id in indexes
                 and used_today(state, now, a.id) < UNANSWERED_FOLLOWUP_CAP_PER_ACCOUNT
                 and not na.daily_cap_block(a, state, now)}            # v5.6: follow-ups use the mailbox's one 24 h cap too
    if not available:
        return None
    rows = na.all_sends(state)
    sources = {}
    for item in queue:
        sources.setdefault(na.normalize_street(item.get("street")), []).append(item)
    # Import manually sent cold openers only when the queue identifies both the listing and recipient.
    known = {_mid(row.get("message_id")) for row in rows}
    for aid, index in indexes.items():
        for sent_at, recipients, subject, mid, *_ in index.messages:
            if not mid or _mid(mid) in known or not timedelta(0) <= now - sent_at <= LOOKBACK:
                continue
            if na.is_warm({"subject": subject}):
                continue
            source = next((q for q in sources.get(na.normalize_street(na.street_of_subject(subject)), ())
                           if str(q.get("to") or "").lower() in recipients), None)
            if source:
                rows.append({**source, "timestamp": sent_at.isoformat(), "_ts": sent_at,
                             "status": "sent", "kind": "touch1", "subject": subject,
                             "message_id": mid, "account": aid})
                known.add(_mid(mid))
    evidence = {**state, "sends": [*state.get("sends", ()), *rows]}
    history = FollowupHistory(evidence)
    fleet = na.load_accounts()
    own = {a.user.lower() for a in fleet}
    known_mids = {row.get("message_id") for row in rows if row.get("message_id")}
    known_mids.update(na.our_message_ids(state))
    inbox = {} if inbox is None else inbox
    verified_inbox = set(inbox)
    lane_rows = [row for row in state.get("sends", ()) if row.get("kind") in STAGES]

    def read(account, *, fresh=False):
        try:
            return na.inbound_messages(account, now, days=15, fresh=fresh)
        except Exception:
            return None

    for rec in sorted(rows, key=lambda row: row["_ts"]):
        mid, account, to = rec.get("message_id"), na.rec_account(rec), rec.get("to")
        if not (mid and to and account in available and rec.get("status") in ("sent", "sent_by_other")
                and rec.get("kind") in OPENERS and not na.is_warm(rec)):
            continue
        age = now - rec["_ts"]
        if age < MIN_SPACING or age > LOOKBACK:
            continue
        q = next((source for source in sources.get(na.normalize_street(rec.get("street")), ())
                  if not telemetry.different_property(rec, source)
                  and (not source.get("to") or na.normalize_counterparty(source["to"]) == na.normalize_counterparty(to))), {})
        if any(q.get(flag) for flag in ("held", "hand_only", "freshness_hold")) or na.is_suppressed(state, to) or na.suppression_reason(to, now):
            continue
        if not mailbox_pool.domain_room(available[account].user, to, lane_rows, now):
            continue
        if na.followup_recipient_skipped(state, rec) or na.recipient_skip(state, q.get("id") or q.get("street_key")):
            continue
        stages = [n for delay, n in CADENCE if age >= delay and not history.hold_reason(rec, now, n)]
        # An old opener with no prior bump still gets Touch 2 first.
        if not stages or (stages == [3] and not history.has_touch2(rec)):
            continue
        status = (na.status_for(rec) or {}).get("status")
        if status in ("pending", "under_contract", "sold", "dead", "off_market", "replied"):
            continue
        if any(row["_ts"] >= rec["_ts"] and na.normalize_counterparty(row.get("to")) == na.normalize_counterparty(to)
               and (row.get("kind") in ("reply", "warm_followup") or str(row.get("status", "")).startswith("bounced"))
               for row in rows):
            continue
        if not na.pg.followup_gate(q or {"to": to}, live=True).ok:
            continue
        stage = min(stages)
        bump = na.touch2_item(rec, q, stage=stage)
        bump.update(id=f"touch{stage}-{mid}", email_verdict=q.get("email_verdict") or rec.get("email_verdict"),
                    attorney_cleared=q.get("attorney_cleared") or rec.get("attorney_cleared"))
        if na.state_block(bump, bump["body"], now=now) or na.copy_problems(bump["body"]):
            continue
        if not na.is_partner(rec) and not outreach_policy.seller_allowed(bump["state"], now, attorney_cleared=bump["attorney_cleared"]):
            continue
        if any(na.operator_engaged(rec, idx, known_mids) for idx in indexes.values()):
            continue
        if any(sub.startswith("re ") and na.street_in(sub, na.normalize_street(rec.get("street")))
               for idx in indexes.values() if not idx.messages for sub in idx.subjects):
            continue  # Legacy cached metadata without Message-IDs can't distinguish an operator follow-up.
        if account not in verified_inbox:
            inbox[account] = read(available[account], fresh=True)
            verified_inbox.add(account)
        if inbox[account] is None:
            continue
        others = [box for box in fleet if box.id not in inbox]
        if others:
            with ThreadPoolExecutor(max_workers=min(11, len(others))) as executor:
                inbox.update(zip((box.id for box in others), executor.map(read, others)))
        readable = {aid: messages for aid, messages in inbox.items() if messages is not None}
        if len(readable) < len(inbox) and conversation.ENABLED:           # v6.6 Part F: one unreadable mailbox = can't tell = no bump
            continue
        probe = {**rec, "related_message_ids": history.message_ids(rec)}
        if any(na.responded(probe, messages, own) for messages in readable.values()):
            continue
        if na.gv_texted(rec, na.normalize_street(rec.get("street")), to, readable):
            continue
        if conversation.touch2_block(rec, now) or conversation.refused(conversation.gate_item(bump, now=now, mailbox=account)):
            continue                                                       # v6.6: a reply on any channel, or the person's gate
        return bump, available[account]
    return None
