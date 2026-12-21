"""Dispatch one deal action through the fleet's existing durable email outbox."""

import logging

from engine import conversation
from engine import channel, bandit_optimizer, deal_ledger, desk_state, kill_switches, mailbox_pool, outreach_policy
from engine.auto_negotiator import _na

LOGGER = logging.getLogger(__name__)


def engaged(deal):
    return sum(bool(b.get("qualified") and b.get("anti_circumvention_confirmed") and not b.get("withdrawn"))
               for b in deal.get("buyers", {}).values())


HUNT_PITCH_KINDS = {"pitch", "metro_pitch"}
OWNER_FIRST = True          # v6.8: a buyer pitch leaves from the mailbox that owns the person's thread (else a fresh thread)
POOL_FALLBACK = True                                             # v8.1.1: hunt pitches never stall on the held primary
ACTIVE_PITCHES_V82 = True                                        # v8.2: tick_priority_desk drains every live deal's pitches
POOL_ROLL = True                                                 # v8.2: a cold buyer pitch rolls to any healthy pool mailbox
ROUTE_SMS_PITCHES = True    # v6.8: a pitch to a phone number is marked routed_sms once it is in the SMS queue


HUNT_BYPASS = True          # v7.3: a verified buyer on an UNDER_CONTRACT / BUYER_HUNT deal is not held by the cold cap (see conversation)


def _verified_buyer(buyer):
    """v7.3: a buyer we may pitch past the cold cap on a hunting deal: never a refused address or a listing agent; a real cash buyer
    (recorded purchases / stated buy box / replied), or an address a verifier stored as SAFE. (Dec 12: none of the blocked Hamilton /
    Fullerton buyers passed real_buyer alone, so the bypass reached nobody.)"""
    from engine import buyer_first, listing_agents
    verdict = str(buyer.get("email_verdict") or "").upper()
    if verdict in ("INVALID", "UNDELIVERABLE"):
        return False
    try:
        if any(listing_agents.is_listing_agent(c) for c in (str(buyer.get("email") or ""), str(buyer.get("phone") or "")) if c):
            return False
    except Exception:                                                # noqa: BLE001 - unreadable list: fall through to the evidence
        pass
    try:
        if buyer_first.real_buyer(buyer):
            return True
    except Exception:                                                # noqa: BLE001 - unreadable registry: the stored verdict decides
        pass
    return verdict.startswith("SAFE")


def _contract(deal):
    """v7.5: a deal we hold a signed seller contract on (engine/contract_blast): priority 1, uncapped buyer outreach."""
    try:
        from engine import contract_blast
        return contract_blast.contract_deal(deal)
    except Exception:                                                # noqa: BLE001
        return False


def _contract_lane():
    from engine import contract_blast
    return contract_blast.LANE


def _cold_cap(account_id, caps, now, contract):
    """v7.5: a contract pitch may use the whole cold cap; any other buyer pitch leaves the warm-reply reserve until 4 PM ET."""
    try:
        from engine import contract_blast
        return contract_blast.cap_for(account_id, caps, now, contract=contract)
    except Exception:                                                # noqa: BLE001
        return caps.get(account_id, 0)


def _contract_buyer(buyer):
    """v7.5: on a signed deal any buyer we hold that is not a refused address or a listing agent passes the cross-deal cold cap (the
    conversation rule still holds two touches per property, the daily cap, annoyed / stopped people and duplicates)."""
    from engine import listing_agents
    if str(buyer.get("email_verdict") or "").upper() in ("INVALID", "UNDELIVERABLE"):
        return False
    try:
        return not any(listing_agents.is_listing_agent(c) for c in (str(buyer.get("email") or ""), str(buyer.get("phone") or "")) if c)
    except Exception:                                                # noqa: BLE001 - unreadable list: fail closed
        return False


def hunting(deal):
    """v6.2c-2 item 2: an accepted / UNDER_CONTRACT / BUYER_HUNT deal: its buyer pitches skip the 1-in-3 metro share and drain from the pool
    mailboxes 8 AM-8 PM (the deal's local time) every day until every matched buyer is reached."""
    from engine import buyer_first, buyer_targets
    return buyer_targets.under_contract(deal) or buyer_first.ready(deal) or _contract(deal)   # v6.8: from READY on; v7.5 signed


def candidates(deals, *, hunting_only=False, prewarm=False, no_buyer_pitches=False):
    """Pending actions in send order. A hunting deal's buyer pitches go first (lane -1) and are not capped at 3 engaged buyers: every
    matched buyer is reached."""
    rows = []
    for d in deals.values():
        if d.get("stage") in ("DEAD", "ASSIGNED_CLOSED"):
            continue
        hunt = hunting(d)
        if hunting_only and not hunt or prewarm and hunt:
            continue
        for a in d.get("actions", {}).values():
            if a["status"] != "pending" or (a["kind"] == "pitch" and engaged(d) >= 3 and not hunt):
                continue
            if (hunting_only and a["kind"] not in HUNT_PITCH_KINDS or prewarm and a["kind"] != "metro_pitch"
                    or no_buyer_pitches and a["kind"] in HUNT_PITCH_KINDS):
                continue
            lane = a.get("lane", 0)
            if hunt and a["kind"] in HUNT_PITCH_KINDS:
                lane = min(-1, lane)            # v6.5: a shortlist wave keeps its own best-first lanes (-1 - points/1000) inside the hunt
                if _contract(d):
                    lane = min(_contract_lane(), lane)    # v7.5: a signed deal's pitches go before every other action
            rows.append((lane, -float(d.get("ev", 0)), d["id"], a["id"]))
    return sorted(rows)


def pending_hunt_pitches(deals=None):
    deals = deal_ledger.doc()["deals"] if deals is None else deals
    return sum(1 for d in deals.values() if d.get("stage") not in ("DEAD", "ASSIGNED_CLOSED") and hunting(d)
               for a in d.get("actions", {}).values() if a.get("status") == "pending" and a.get("kind") in HUNT_PITCH_KINDS)


METRO_SHARE = 3          # v5.6: a metro buyer pitch takes at most 1 of every 3 cold slots


def is_metro(rec):
    return rec.get("dispo_kind") == "metro_pitch" or (
        rec.get("kind") == "dispo" and str(rec.get("subject") or "").startswith("Cash investor lead in"))


def metro_share_block(state, now):
    """"" when a metro pitch may take the next cold slot: none of the fleet's last METRO_SHARE - 1 cold sends was one."""
    na = _na()
    cold = [r for r in na.all_sends(state) if not na.is_warm(r)
            and (na._is_sent_status(str(r.get("status") or "")) or str(r.get("status") or "").startswith("bounced"))]
    recent = cold[-(METRO_SHARE - 1):]
    return "metro_share_1_in_3" if any(is_metro(r) for r in recent) else ""


SKIP_WRITES = True       # v6.8: why a pending buyer pitch did not go is recorded on the action (once per reason change)


def note_skip(key, aid, reason, now):
    """Record why a pending action was skipped this cycle (a reason CODE, never an address). Written only when the reason changes."""
    if not SKIP_WRITES or not reason:
        return
    try:
        deal = deal_ledger.doc()["deals"].get(key) or {}
        a = (deal.get("actions") or {}).get(aid) or {}
        if a.get("last_skip") == reason:
            return
        with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
            row = ((doc["deals"].get(key) or {}).get("actions") or {}).get(aid)
            if row is not None and row.get("status") == "pending":
                row["last_skip"] = str(reason)[:60]
                row["last_skip_at"] = now.isoformat()
    except Exception:                                                # noqa: BLE001 - bookkeeping never stops a send
        LOGGER.debug("skip note failed", exc_info=True)


RETIRE_UNSENDABLE = True    # v7.0c: a buyer pitch that can never go leaves the pending lane as "skipped" (off: v7.0b, pending forever)
# Skip codes that will not change by waiting: the buyer is outside this deal's box or list, the address is dead / risky / stopped, or the
# person is past the unanswered-touch cap. A cap / gap / quiet-hours / daily-limit skip stays pending (it clears by itself).
PERMANENT_SKIPS = frozenset({"not_on_deal_buyer_list", "withdrawn", "buy_box_mismatch", "risky_address", "dead_domain", "stop_list",
                             "conversation:cold_cap", "conversation:annoyed", "conversation:warm_done", "hand_handled",
                             "unverified_claims"})


# v7.3c: buyer pitches retired before the v7.3b hunt unlock (verified buyers on a hunting deal: per-deal cold cap, looser box, greeting
# repair) are put back on the pending lane ONCE, so the unlock reaches the buyers it was written for. A pitch that still can't go is
# retired again and stays retired (revived_hunt is never cleared).
REVIVE_HUNT_SKIPS = True
REVIVABLE_SKIPS = frozenset({"conversation:cold_cap", "buy_box_mismatch"})


def revive_hunt_skips(now):
    if not REVIVE_HUNT_SKIPS or not deal_ledger.path().exists():
        return 0
    revived = 0
    try:
        hunt_keys = {k for k, d in (deal_ledger.doc().get("deals") or {}).items()
                     if d.get("stage") not in ("DEAD", "ASSIGNED_CLOSED") and hunting(d)}
        if not hunt_keys:
            return 0
        with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
            for key in hunt_keys:
                for row in ((doc["deals"].get(key) or {}).get("actions") or {}).values():
                    if (row.get("kind") in HUNT_PITCH_KINDS and row.get("status") == "skipped" and not row.get("revived_hunt")
                            and row.get("last_skip") in REVIVABLE_SKIPS):
                        row.update(status="pending", revived_hunt=now.isoformat(), updated=now.isoformat())
                        revived += 1
    except Exception:                                                # noqa: BLE001 - bookkeeping never stops a send
        LOGGER.debug("revive failed", exc_info=True)
    return revived


# v8.2: pitches on a live deal that the old cross-deal cold cap retired, or that the 2-hour reaper / a full or held mailbox expired, go back
# on the pending lane ONCE (revived_v82), unless the same buyer already has a live or sent action on that deal. Expired rows count only
# when they expired within REVIVE_WINDOW.
REVIVE_V82 = True
REVIVE_V82_SKIPS = frozenset({"conversation:cold_cap"})
REVIVE_V82_EXPIRED = frozenset({"stale_gt_2h", "mailbox_cap_or_gap", "no_pool_mailbox"})
REVIVE_WINDOW_HOURS = 72
_LIVE_STATUSES = {"pending", "reserved", "sent", "routed_sms", "held"}


def revive_active_skips(now):
    if not REVIVE_V82 or not deal_ledger.path().exists():
        return 0
    revived = 0
    try:
        from datetime import datetime, timedelta
        keys = {k for k, d in (deal_ledger.doc().get("deals") or {}).items() if deal_ledger.active_buyer_deal(d)}
        if not keys:
            return 0
        with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
            for key in keys:
                actions = (doc["deals"].get(key) or {}).get("actions") or {}
                live = {str(r.get("to") or "").lower() for r in actions.values() if r.get("status") in _LIVE_STATUSES}
                for row in actions.values():
                    if row.get("kind") not in HUNT_PITCH_KINDS or row.get("revived_v82"):
                        continue
                    to = str(row.get("to") or "").lower()
                    ok = row.get("status") == "skipped" and row.get("last_skip") in REVIVE_V82_SKIPS
                    if row.get("status") == "expired" and (row.get("expired_reason") in REVIVE_V82_EXPIRED
                                                           or row.get("last_skip") in REVIVE_V82_EXPIRED):
                        try:
                            at = datetime.fromisoformat(str(row.get("expired_at") or row.get("updated") or ""))
                            ok = now - at <= timedelta(hours=REVIVE_WINDOW_HOURS)
                        except (TypeError, ValueError):
                            ok = False
                    if not ok or not to or to in live:
                        continue
                    row.update(status="pending", revived_v82=now.isoformat(), updated=now.isoformat())
                    live.add(to)
                    revived += 1
    except Exception:                                                # noqa: BLE001 - bookkeeping never stops a send
        LOGGER.debug("revive v8.2 failed", exc_info=True)
    return revived


# v8.2 (operator 2026-12-17, P4: "HOLD cold seller sends whenever ANY Priority 1-3 buyer email or text is waiting"): the e-mail buyer pitches
# on live deals that are waiting only for a mailbox (no skip yet, or a capacity / pacing skip). national_autopilot.seller_hold reads it.
WAITING_SKIPS = frozenset({"", "mailbox_cap_or_gap", "no_pool_mailbox", "metro_share", "quiet_hours", "conversation:daily_cap"})


def buyer_pitches_waiting(now=None):
    if not deal_ledger.path().exists():
        return 0
    n = 0
    try:
        for d in (deal_ledger.doc().get("deals") or {}).values():
            if not isinstance(d, dict) or not deal_ledger.active_buyer_deal(d):
                continue
            for a in (d.get("actions") or {}).values():
                if (isinstance(a, dict) and a.get("kind") in HUNT_PITCH_KINDS and a.get("status") == "pending"
                        and "@" in str(a.get("to") or "") and str(a.get("last_skip") or "") in WAITING_SKIPS):
                    n += 1
    except Exception:                                                # noqa: BLE001 - an unreadable ledger holds nothing
        return 0
    return n


def retire(key, aid, reason, now):
    """A pending cold buyer pitch that can never go: status "skipped" with its reason code (never an address). With RETIRE_UNSENDABLE off
    only the skip is noted (v7.0b behavior)."""
    if not RETIRE_UNSENDABLE:
        note_skip(key, aid, reason, now)
        return
    try:
        with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
            row = ((doc["deals"].get(key) or {}).get("actions") or {}).get(aid)
            if row is not None and row.get("status") == "pending":
                row.update(status="skipped", last_skip=str(reason)[:60], last_skip_at=now.isoformat(), updated=now.isoformat())
    except Exception:                                                # noqa: BLE001 - bookkeeping never stops a send
        LOGGER.debug("retire failed", exc_info=True)


def with_disclosures(body, deal, opt_out_line=""):
    """v8.2: the deal's `buyer_disclosures` sentences (engine/deal_ledger.buyer_disclosures) added once, above our sign-off footer."""
    rows = [x for x in deal_ledger.buyer_disclosures(deal) if x[:40].casefold() not in (body or "").casefold()]
    if not rows:
        return body
    block = "Disclosure: " + " ".join(rows)
    text = body or ""
    cut = text.find(opt_out_line) if opt_out_line else -1
    if cut > 0:
        head = text[:cut].rstrip()
        split = head.rfind("\n\n")
        if split > 0:
            return head[:split].rstrip() + "\n\n" + block + head[split:] + "\n" + text[cut:]
    return text.rstrip() + "\n\n" + block


def stored_safe(dest):
    """The buyer registry's stored verdict for this address is SAFE (the verifier said so when the buyer was added)."""
    try:
        from engine import anthropic_dispo_brain
        return any(str(r.get("email") or "").lower() == dest and str(r.get("email_verdict") or "").upper().startswith("SAFE")
                   for r in anthropic_dispo_brain.registry())
    except Exception:                                                # noqa: BLE001
        return False


CATCH_ALL_GMAIL = True       # v8.2.2/v8.3.0: a catch-all buyer address goes only from a Gmail pool mailbox (never blocked, never a Workspace seat)
CATCH_ALL_NEEDS_GMAIL = "catch_all_needs_gmail_pool"


def gmail_pool(account) -> bool:
    na = _na()
    return bool(account) and not getattr(account, "primary", False) and account.id != "primary" and not na.is_workspace(account)


def cold_send_block(dest, state, now, *, metro=False, hunt=False, stored_verdict="", account=None):
    """The cold-mail send-time checks every buyer pitch passes (v5.6): the global stop list, the deliverability shield
    (role / relay / risky domains), a dead domain in DNS, the address verifier, and the metro share of cold slots."""
    from engine import cold_guard
    na = _na()
    if na.suppression_reason(dest, now) or na.is_suppressed(state, dest):
        return "stop_list"
    from engine import send_lockdown
    if send_lockdown.hand_reason(dest):                              # v8.2.12: the operator handles this person by hand (any deal)
        return "hand_handled"
    if why := cold_guard.risky_address(dest):
        return "risky_address: " + why
    if why := cold_guard.dead_domain(dest):
        return "dead_domain: " + why
    verdict = na.recipient_verdict({"to": dest})
    if verdict != na.VERDICT_SAFE:
        # v6.8: a verifier that can't answer right now (credits out, provider down) is not a "no": a buyer whose address was verified
        # SAFE when they were added still gets the pitch. An INVALID / risky verdict always stops it.
        unsure = str(verdict).upper() in {"UNVERIFIED_FAIL_CLOSED", "UNCERTAIN", "UNKNOWN", ""}
        catch_all = CATCH_ALL_GMAIL and str(verdict).upper().startswith("CATCH_ALL")
        if catch_all:                                                 # operator rule: catch-all = Gmail pools only, never parked
            if account is None:
                return "recipient_not_verified:" + str(verdict)[:24]   # a caller that hasn't picked a mailbox: unchanged
            if not gmail_pool(account):
                return CATCH_ALL_NEEDS_GMAIL
        elif not (unsure and (str(stored_verdict).upper().startswith("SAFE") or stored_safe(dest))):
            return "recipient_not_verified:" + str(verdict)[:24]
    if metro and not hunt and (why := metro_share_block(state, now)):     # v6.2c-2: a hunting deal's pitches skip the 1-in-3 share
        return why
    return ""


def finish(key, action, status, mid, mailbox, now):
    with desk_state.edit(deal_ledger.path(), {"deals":{}}) as doc:
        d = doc["deals"][key]
        a = d["actions"][action]
        a.update(status=status, message_id=mid, mailbox=mailbox, updated=now.isoformat())
        if status == "sent":
            a.setdefault("sent_at", now.isoformat())
            buyer = d.setdefault("buyers", {}).get(a.get("buyer") or a["to"], {})
            if a["kind"] in {"terms", "metro_pitch"}:
                buyer.update(terms_sent_id=mid, terms_mailbox=mailbox)
            if a["kind"] == "request_booking":
                buyer["booking_requested_id"] = mid


def reconcile_metro(now):
    na = _na()
    intents = {i["rfc_message_id"]: i for i in na.outbox_load()["intents"]}
    for deal in deal_ledger.doc()["deals"].values():
        for action in deal.get("actions", {}).values():
            if action["kind"] != "metro_pitch" or action["status"] not in {"reserved", "unknown"}:
                continue
            mid = action.get("message_id")
            intent = intents.get(mid)
            if intent and intent["status"] == "CONFIRMED_SENT":
                finish(deal["id"], action["id"], "sent", mid, action["mailbox"], now)
            elif intent and intent["status"] == "CONFIRMED_FAILED":
                finish(deal["id"], action["id"], "pending", mid, action["mailbox"], now)
            elif not intent and action["status"] == "reserved":
                claimed = na.parse_iso(action.get("claimed_at"))
                if claimed and now - claimed >= na.PENDING_STALE:
                    finish(deal["id"], action["id"], "pending", mid, action["mailbox"], now)


TEASER_PER_BUYER_DAY = True   # v8.2.13: one buyer teaser per buyer a day across deals (signed-deal contract pitches excepted)
TEASER_WINDOW_HOURS = 24


def teased_recently(deals, dest, now, *, skip_key=None):
    """True when this buyer address got a cold teaser (pitch / metro_pitch) on ANY deal in the window.
    Dec 17-18: one Dayton buyer got the same "Still buying in Dayton?" teaser five times from three mailboxes, one per deal."""
    from datetime import datetime, timedelta
    since = now - timedelta(hours=TEASER_WINDOW_HOURS)
    for key, deal in deals.items():
        for a in (deal.get("actions") or {}).values():
            if a.get("kind") not in HUNT_PITCH_KINDS or str(a.get("to") or "").lower() != dest:
                continue
            if a.get("status") not in ("sent", "reserved"):
                continue
            stamp = a.get("updated") or a.get("claimed_at") or ""
            try:
                when = datetime.fromisoformat(str(stamp))
            except ValueError:
                return True                                  # a sent teaser with no readable time: assume it was today
            if when.tzinfo is None:
                when = when.replace(tzinfo=now.tzinfo)
            if when >= since:
                return True
    return False


def dispatch(now, accounts, state, used, caps, *, metro_only=False, hunting_only=False, prewarm=False, no_buyer_pitches=False):
    """prewarm (v6.7, operator 2026-12-10: every live deal pre-warmed with buyers, not only the hunting ones): only a NON-hunting deal's
    metro teaser, and it may take this one slot past the 1-in-3 metro share (the caller grants at most one such slot a cycle).
    no_buyer_pitches: everything but buyer pitches (tick_send: the cold slot is the sellers'; tick_priority_desk sends the pitches)."""
    if not deal_ledger.path().exists():
        return None
    revive_hunt_skips(now)
    revive_active_skips(now)
    na = _na()
    deals = deal_ledger.doc()["deals"]
    for _, _, key, aid in candidates(deals, hunting_only=hunting_only, prewarm=prewarm, no_buyer_pitches=no_buyer_pitches):
        d = deals[key]
        a = d["actions"][aid]
        from engine.deal_controls import MARKETING, stopped
        if stopped(d):
            continue
        if a["kind"] in MARKETING:
            from engine.deal_underwriting import is_viable_for_buyer_blast
            if not is_viable_for_buyer_blast(d, now=now)[0]:
                continue
        hunt_pitch = a["kind"] in HUNT_PITCH_KINDS and hunting(d)
        dest = a["to"].lower()
        thread = a.get("thread") or {}
        if metro_only and a["kind"] != "metro_pitch" and not hunt_pitch and not (
                ACTIVE_PITCHES_V82 and a["kind"] in HUNT_PITCH_KINDS and deal_ledger.active_buyer_deal(d)):
            continue                                                 # v8.2: a live deal's pitch drains here even before it is "hunting"
        if a["kind"] == "metro_pitch" and not kill_switches.allow("METRO_BLAST_ENABLED", f"metro pitch {aid}", LOGGER):
            continue
        cold = a["kind"] in {"pitch", "metro_pitch"}
        if not outreach_policy.open_now(d, now) or not cold and not thread.get("message_id"):
            continue
        if not cold and thread.get("sender",dest).lower() != dest:
            continue
        if "@" not in dest:
            from engine import sms_transport
            queued = sms_transport.enqueue_action(d, a, now)
            if cold and ROUTE_SMS_PITCHES and (queued or sms_transport.queued(a["id"])):
                finish(key, aid, "routed_sms", "", "telnyx", now)   # v6.8: a phone pitch lives in the SMS queue, not "pending" forever
            continue
        if dest == d.get("agent_email") and not cold and channel.pick(d, now) == "sms":    # v5.8: they text, or 48 h of e-mail silence
            from engine import sms_transport
            if sms_transport.enqueue_action(d, {**a, "to": d.get("agent_phone")}, now):
                finish(key, aid, "routed_sms", "", "telnyx", now)
            continue
        if channel.is_voice_relay(dest):                                  # v5.8: never e-mail a Google Voice relay
            continue
        # v7.0c (2026-12-11: a ready deal had 15 shortlisted buyers and 0 pitches): the buyer checks run BEFORE a mailbox is picked, and a
        # pitch that can never go to this buyer on this deal (not on the deal's buyer list, outside their stated buy box) leaves the pending
        # lane as "skipped" with its reason, so it no longer sits there forever and the shortlist blast can stage the next buyer instead.
        b = d.get("buyers", {}).get(dest)
        seller = dest == d.get("agent_email")
        if not seller and (not b or b.get("withdrawn")):
            if cold:
                retire(key, aid, "not_on_deal_buyer_list" if not b else "withdrawn", now)
            continue
        if cold and b and not (deal_ledger.fits_buyer(d, b) or hunt_pitch and deal_ledger.fits_buyer_hunt(d, b)):
            retire(key, aid, "buy_box_mismatch", now)
            continue
        contract_pitch = bool(hunt_pitch and _contract(d))
        if (TEASER_PER_BUYER_DAY and cold and not seller and not contract_pitch
                and teased_recently(deals, dest, now)):
            note_skip(key, aid, "buyer_teased_today", now)           # waits for tomorrow; never a second teaser the same day
            continue
        hunt_verified = bool(hunt_pitch and b and HUNT_BYPASS and (_verified_buyer(b) or contract_pitch and _contract_buyer(b)))
        choices = sorted((acct for acct in accounts if not thread.get("mailbox") or acct.id == thread["mailbox"]),
                         key=lambda acct: used.get(acct.id, 0)/max(1,caps.get(acct.id,1)))
        if hunt_pitch:                                              # v6.2c-2: hunting pitches leave from the pool mailboxes
            choices = [acct for acct in choices if acct.id != "primary"]
            if not choices and cold and POOL_FALLBACK and thread.get("mailbox") == "primary":
                # v8.1.1 (Dec 16: 50 hunt pitches expired "no_pool_mailbox"): a buyer whose old thread sits in the held primary gets
                # the new deal's pitch from a pool mailbox; a fresh pitch needs no thread pin
                choices = sorted((acct for acct in accounts if acct.id != "primary"),
                                 key=lambda acct: used.get(acct.id, 0)/max(1,caps.get(acct.id,1)))
        owner = conversation.owner_mailbox(dest) if cold and OWNER_FIRST and not thread.get("mailbox") else ""
        if owner and (owned := [acct for acct in accounts if acct.id == owner
                                and not (hunt_pitch and POOL_FALLBACK and acct.id == "primary")]):
            choices = owned                                         # v6.8 (Dec 10: 7 Hamilton pitches skipped as not_owner_mailbox): the
                                                                    # buyer's own mailbox sends, the primary included, inside its cold cap
                                                                    # (v8.1.1: never the primary for a hunt pitch)
        def _can(x):
            return (not cold or used.get(x.id, 0) < _cold_cap(x.id, caps, now, contract_pitch)   # cold cap
                    and mailbox_pool.ready(x, state, now)
                    and mailbox_pool.domain_room(x.user, dest, state.get("sends", []), now))
        account = next((x for x in choices if _can(x)), None)
        if account and na.daily_cap_block(account, state, now):              # v5.6: replies use the same 24 h cap
            account = None
        rolled = False
        if cold and not account and POOL_ROLL:
            # v8.2 (Dec 16: 50 buyer pitches skipped "no_pool_mailbox" / "mailbox_cap_or_gap" while other pool mailboxes had room): a
            # cold pitch whose pinned / owner mailbox can't send now (held, paused, at its cap or gap) rolls to the healthy pool mailbox
            # furthest behind its own cap: a fresh thread from a mailbox that may send. The primary is never a roll target.
            pool = sorted((acct for acct in accounts if acct.id != "primary" and acct not in choices),
                          key=lambda acct: used.get(acct.id, 0)/max(1, caps.get(acct.id, 1)))
            account = next((x for x in pool if _can(x) and not na.daily_cap_block(x, state, now)), None)
            rolled = account is not None
        if not account:
            if cold:
                note_skip(key, aid, "no_pool_mailbox" if not choices else "mailbox_cap_or_gap", now)
            continue
        why = cold and cold_send_block(dest, state, now, metro=a["kind"] == "metro_pitch", hunt=hunt_pitch or prewarm,
                                       stored_verdict=(b or {}).get("email_verdict") or "", account=account)
        if why == CATCH_ALL_NEEDS_GMAIL:                              # v8.2.2: move a catch-all address to a Gmail pool mailbox with room
            alt = next((x for x in sorted(accounts, key=lambda acct: used.get(acct.id, 0)/max(1, caps.get(acct.id, 1)))
                        if gmail_pool(x) and _can(x) and not na.daily_cap_block(x, state, now)), None)
            if alt is not None:
                account, rolled, why = alt, True, ""
            else:
                note_skip(key, aid, "catch_all_waits_gmail_pool", now)
                continue
        if why:
            code = why.split(":")[0] if why.startswith(("risky", "dead")) else why
            if code in PERMANENT_SKIPS:
                retire(key, aid, code, now)                 # never sendable: off the pending lane (the next buyer takes the slot)
            else:
                note_skip(key, aid, code, now)
            continue
        if seller and not outreach_policy.seller_allowed(d["state"], now):
            continue
        body = outreach_policy.clean(a["body"])
        if a.get("kind") == "address_and_window":
            body = outreach_policy.buyer_release(d, booking="I will confirm your proposed time" in body)
        if seller:
            body = outreach_policy.seller_copy(body, d["state"])
        subject = a["subject"] if cold else thread.get("subject", "")
        if not seller and a.get("kind") in ("pitch", "metro_pitch", "price_update"):     # v8.1: the deal's one buyer price at send time
            from engine import sms_transport
            if sms_transport.CANONICAL_PITCH_PRICE:
                body, subject = sms_transport.canonical_price_text(body, d), sms_transport.canonical_price_text(subject, d)
        if not seller and a.get("kind") in ("pitch", "metro_pitch", "price_update"):
            body = with_disclosures(body, d, na.hc.OPT_OUT_LINE)       # v8.2: the deal's buyer disclosures ride in every pitch
        if not seller:
            from engine import contract_blast
            body = contract_blast.scrub_buyer_deadline(body, d, key)   # v8.2.2: never our inspection deadline in buyer copy
        if not cold and not subject.lower().startswith("re:"):
            subject = "Re: " + subject
        if not seller:
            from engine.anthropic_dispo_brain import without_own_footer
            try:                                            # our own postal footer is not the property: guard the text above it
                outreach_policy.anti_circumvention_guard(without_own_footer(body) + "\n" + subject, d, b)
            except ValueError:
                if cold:
                    note_skip(key, aid, "buyer_guard", now)
                continue
            if cold and body.lstrip().startswith("Hi there,"):          # v6.8: greet a buyer by the first name we have
                from engine import buyer_shortlist
                hi = buyer_shortlist._hi((b or {}).get("name"))
                if hi != "Hi there,":
                    body = body.replace("Hi there,", hi, 1)
        if cold and na.hc.OPT_OUT_LINE not in body:
            op = na.hc.operator()
            body += "\n\n" + str(op.get("name") or "Maharsh Khatri") + ", " + str(op.get("postal") or "") + "\n" + na.hc.OPT_OUT_LINE
        if (outreach_policy.cold_error(subject,body) if cold else outreach_policy.copy_error(body + "\n" + subject)) or na.suppression_reason(dest, now):
            if cold:
                note_skip(key, aid, "copy_or_stop_list", now)
            continue
        from engine import verified_copy                              # v8.2.14: a verified-facts-only deal's copy states only verified facts
        if not seller and verified_copy.problems(body + "\n" + subject, d):
            retire(key, aid, "unverified_claims", now)         # stale copy is never replayed: a fresh pitch is written from the record
            continue
        if thread.get("message_id") and any(r.get("in_reply_to") == thread["message_id"] and
              r.get("kind") == "reply" and r.get("status") == "sent" for r in state.get("sends", [])):
            continue
        if a["kind"]=="request_booking":
            from datetime import datetime,timedelta
            pending = d.get("buyers",{}).get(a.get("buyer"),{}).get("pending_slot")
            if not pending or datetime.fromisoformat(pending) < now + timedelta(hours=float(d.get("notice_hours") or 0)):
                with desk_state.edit(deal_ledger.path(),{"deals":{}}) as doc:
                    current = doc["deals"][key]
                    current["actions"][aid]["status"]="expired"
                    b=current["buyers"][a["buyer"]]
                    deal_ledger.enqueue(current,"reschedule",a["buyer"],"Could you send a later walkthrough time that allows the listing side enough notice?",aid,thread=b["thread"])
                continue
        cc = thread.get("cc", []) if seller else []
        if any(na.suppression_reason(x, now) for x in cc):
            continue
        if cold and not seller:                                       # v7.3: "Hi there," never goes when the person's first name is known
            body = conversation.repair_greeting(dest, body, stored=str((b or {}).get("name") or ""))
        conv_kind = (("buyer_hunt_pitch" if hunt_verified else "buyer_pitch") if not seller else "pitch") if cold else "auto"
        healthy = [acct.id for acct in accounts] if cold and OWNER_FIRST else None    # an owner that can't send now: a fresh thread elsewhere
        if rolled and healthy is not None:                              # v8.2: the owner can't send now, so it is not "healthy" for this pitch
            healthy = [acct.id for acct in accounts if acct.id == account.id or acct.id != "primary" and _can(acct)]
        if why := conversation.refused(conversation.may_send(dest, "email", conv_kind, body, d["street"], now, mailbox=account.id,
                                                             healthy_mailboxes=healthy)):
            if cold:
                code = "conversation:" + why.replace("conversation: ", "").split(":")[0]
                if code in PERMANENT_SKIPS:
                    retire(key, aid, code, now)
                else:
                    note_skip(key, aid, code, now)
            continue                                                         # v6.6: the person's whole history, every mailbox and channel
        msg, mid = na.build_message(dest, subject, body, cold=cold, in_reply_to=thread.get("message_id"),
                          references=" ".join(filter(None,[*thread.get("references",[]),thread.get("message_id")])) or None, account=account)
        if cc:
            msg["Cc"] = ", ".join(cc)
        from engine import outbound_authorization
        from engine import send_lockdown
        decision = outbound_authorization.authorize_email(
            msg, primary=bool(getattr(account, "primary", False)), deal=d,
            purpose=("marketing" if cold else "automatic_reply"),
            operator=send_lockdown.operator_active())
        if not decision.allowed:
            if cold:
                note_skip(key, aid, "authorization:" + decision.code, now)
            continue
        with desk_state.edit(deal_ledger.path(), {"deals":{}}) as doc:
            current = doc["deals"][key]
            row = current["actions"][aid]
            if row["status"] != "pending" or current.get("stage") in ("DEAD","ASSIGNED_CLOSED") or current.get("buyers",{}).get(dest,{}).get("withdrawn"):
                continue
            row.update(status="reserved", message_id=mid, mailbox=account.id, claimed_at=now.isoformat())
        rec = {"message_id":mid, "item":aid, "deal_id":key,"account":account.id, "to":dest, "subject":subject,
               "street":d["street"], "state":d["state"],"timestamp":na.utc_iso(now),"status":"sending",
               "sender_domain":account.user.rpartition("@")[2],"kind":"dispo" if cold else "reply",
               "in_reply_to":thread.get("message_id"),"track":"deal" if seller else "partner","dispo_kind":a["kind"]}
        try:
            intent = na.outbox_add(message_id=mid, mailbox=account.id,recipient=dest,kind=rec["kind"],now=now,subject=subject,item=aid)
        except na.DispatchBlocked:
            finish(key,aid,"pending" if a["kind"] == "metro_pitch" else "held",mid,account.id,now)
            continue
        state.setdefault("sends", []).append(rec)
        na.save_state(state)
        try:
            with na.dispatch_guard(dest, now):
                na.send_smtp(msg, **na._kw(account))
        except Exception as exc:
            uncertain = na.classify_send_failure(exc) == "ambiguous"
            rec["status"] = "ambiguous" if uncertain else "failed"
            na.outbox_update(intent["intent_id"], now, status="AMBIGUOUS_PENDING" if uncertain else "CONFIRMED_FAILED", last_error=type(exc).__name__)
            na.save_state(state)
            finish(key,aid,"unknown" if uncertain else "pending",mid,account.id,now)
            return {"action":rec["status"],"account":account.id}
        rec["status"] = "sent"
        if a["kind"] == "metro_pitch":
            na.acct_state(state, account.id)["last_smtp_accept"] = na.utc_iso(now)
        na._pace(state, account.id, now, None)
        na.save_state(state)
        na.outbox_update(intent["intent_id"],now,status="CONFIRMED_SENT",resolved_at_utc=na.utc_iso(now))
        finish(key, aid, "sent", mid, account.id, now)
        conversation.outbound_email(dest, body, kind="pitch" if cold else "auto", mailbox=account.id, street=d["street"], message_id=mid, now=now)
        bandit_optimizer.log("sent", d, mid, mid, now)
        return {"action":"sent","kind":a["kind"],"account":account.id,"message_id":mid}
    return None
