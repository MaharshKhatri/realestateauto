#!/usr/bin/env python3
"""Mail hub: read, answer and draft in ALL FIVE mailboxes (primary, pool1 .. pool4) from one CLI, with every send-time gate in force.

The Claude connector reaches only the primary Gmail. This tool uses the same IMAP / SMTP app-password logins the national sender already has (core/mail.py, .env), so a reply that
lands in a pool mailbox can be read, answered from THAT mailbox and drafted there without copying anything between inboxes. It is read-only on the mailboxes (BODY.PEEK,
INBOX / Spam selected read-only); the writes are sent replies, an explicit draft cleanup, and local files.

    python scripts/mail_hub.py --inbox [--mailbox all|primary|pool1..pool4] [--days 7] [--json]
    python scripts/mail_hub.py --thread --mailbox pool2 --uid 123 [--folder inbox|spam]       full thread text; attachments saved to data/attachments/<street>/
    python scripts/mail_hub.py --reply  --mailbox pool2 --uid 123 --body-file reply.txt [--dry-run] [--send-at "2026-11-28 08:05"]   (Eastern; the daemon sends it then)
    python scripts/mail_hub.py --purge-bot-drafts [--dry-run]                             move old bot drafts to Gmail Trash
    python scripts/mail_hub.py --approvals list [--all] | send ID | edit ID [--body-file F] | reject ID
    python scripts/mail_hub.py --auto-qual on|off|status                                       on = live hands-free first replies; off = shadow_approval (default)
    python scripts/mail_hub.py --auto-run                                                      one pass of the engine (the daemon starts this every few minutes)
    python scripts/mail_hub.py --outbox [--all] [--reconcile]                                  sends SMTP never confirmed (settled against Gmail Sent, never re-sent)
    python scripts/mail_hub.py --auto-mode full_autonomous|live|shadow_approval|status         full_autonomous = Claude API negotiator (needs the API key in .env; verified live first);
                                                                                               turning it on also sets llm_mode price_free_live when no llm_mode was chosen yet
    python scripts/mail_hub.py --llm-mode off|shadow|price_free_live|priced_live|status         what the LLM engine may DO: shadow (default) = every draft to the approval queue, nothing sent;
                                                                                               price_free_live = price-free replies go by themselves (auto states); priced_live = numbers too (MI / OH / IN / TN only)
    python scripts/mail_hub.py --live-check                                                    one real $0.0001 API call: proves the key, the model ids and the request shape

A reply passes EVERY gate before it leaves: a known recipient, not do-not-contact / bounced / opted out, the state gate (blocked states, Indiana's statutory sentence + legal name,
Michigan's holding-out words and principal-deal limit, inquiry-only states), copy lint (no em-dash, markdown, stock phrases), the buyer guard (no uncontracted street address to a
partner), the mailbox's rolling 24-hour reply cap, a 3-minute gap since that mailbox's last message and the 8 AM-8 PM ET reply window. It goes out FROM the mailbox that owns the
thread, threaded (In-Reply-To / References / "Re:"), is logged in data/overnight_drops/chat3_send_log.json, and lands in Gmail Sent, which is what stops a Touch-2 bump.
"""
from __future__ import annotations

import argparse
import contextlib
import faulthandler
import json
import os
import re
import signal
import sys
import textwrap
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from engine import auto_negotiator as an  # noqa: E402

ATTACH_ROOT = ROOT / "data" / "attachments"                      # git-ignored (.gitignore: data/attachments/)


def _na() -> Any:
    return an._na()


def finalize_body(body: str, *, state: str, account: Any) -> str:
    """The text of a reply as it will be sent: a sign-off (no opt-out line or postal footer: it is a live thread), the state's statutory lines (Indiana) and,
    from a brokerage-sounding mailbox, the principal-not-agent line. Idempotent."""
    na = _na()
    op = na.hc.operator()
    text = na.hc.strip_reply_footer(body.strip("\n"), op)
    if not re.search(r"(?im)^(?:thanks|thank you|best|regards|sincerely)[,!. ]*$", text) and not text.rstrip().endswith(op.get("first") or "Maharsh"):
        text += f"\n\nThanks,\n{op.get('first') or 'Maharsh'}"
    text = na.hc.branded(text, op)
    text = na.ensure_state_disclosure(text, state, na.sg.LISTING_INQUIRY)
    text = na.with_principal_line(text, account)
    acct_user = getattr(account, "user", None) or getattr(account, "email", None) or ""
    if na.hc.MAILBOX_SIGNATURES and acct_user:
        text = na.hc.apply_mailbox_signature(text, acct_user, op, cold=False)
    return text


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:48] or "thread"


def _ctx() -> tuple[Any, dict[str, Any], an.ThreadIndex, Any]:
    na = _na()
    st = na.load_state()
    queue = na.load_queue()
    try:
        partners = na.load_partner_queue()
    except Exception:                                            # noqa: BLE001
        partners = []
    return na, st, an.build_index(st, queue, partners), an.GmailIO()


def _mailboxes(io: Any, wanted: str) -> list[str]:
    if wanted in ("all", ""):
        return list(io.accounts)
    if wanted not in io.accounts:
        raise SystemExit(f"unknown mailbox {wanted!r}; use all or one of: {', '.join(io.accounts)}")
    return [wanted]


def _fetch_one(io: Any, mailbox: str, uid: int, folder: str, keep_data: bool = False) -> an.Inbound:
    got = io.fetch(mailbox, folder, 1, only_uid=uid, keep_data=keep_data)
    if not got:
        raise SystemExit(f"no message with UID {uid} in {mailbox} {folder} (UIDs are per mailbox and per folder; use --folder spam for the Spam folder)")
    return got[0]


# -- --inbox -----------------------------------------------------------------------------------------------------------------------
def cmd_inbox(args: argparse.Namespace) -> int:
    na, st, idx, io = _ctx()
    rows: list[dict[str, Any]] = []
    errors: list[str] = []
    for mb in _mailboxes(io, args.mailbox):
        for folder in ("inbox", "spam"):
            try:
                msgs = io.fetch(mb, folder, args.days, relevant=lambda info: not info["bulk"])
            except Exception as exc:                              # noqa: BLE001
                errors.append(f"{mb} {folder}: {type(exc).__name__}")
                continue
            for m in msgs:
                if not m.human:
                    continue
                rec = idx.relate(m)
                v = an.classify(m, track=(rec or {}).get("track") or "deal", state=(rec or {}).get("state")) if rec else None
                rows.append({"mailbox": mb, "folder": folder, "uid": m.uid, "date": m.date, "from": f"{m.sender_name} <{m.sender}>".strip(), "subject": m.subject,
                             "thread": m.thread_root, "attachments": [f"{a.filename} ({a.size // 1024} KB)" for a in m.attachments], "excerpt": an.core_text(m.text)[:320],
                             "relation": (f"OUR {rec.get('track', 'deal').upper()} THREAD ({rec.get('street') or '?'}, {rec.get('state') or '?'})" if rec else "other human mail"),
                             "scenario": v.scenario if v else "", "auto_ok": bool(v and v.auto_ok)})
    rows.sort(key=lambda r: r["date"])
    if args.json:
        print(json.dumps([{**r, "date": r["date"].isoformat()} for r in rows], indent=1))
        if errors:
            print("\n".join(errors),file=sys.stderr)
            return 1
        return 0
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    ours = [r for r in rows if r["relation"].startswith("OUR")]
    other = [r for r in rows if not r["relation"].startswith("OUR")]
    print(f"{len(rows)} human inbound message(s) in the last {args.days} day(s) across {', '.join(_mailboxes(io, args.mailbox))} (INBOX + Spam; bounces, out-of-office, "
          f"newsletters, Voice relays and our own alerts left out): {len(ours)} on our own threads, {len(other)} other.")
    for title, group in (("REPLIES ON OUR THREADS", ours), ("OTHER HUMAN MAIL", other)):
        print(f"\n=== {title} ({len(group)}) ===")
        for r in group:
            print(f"\n[{r['mailbox']}] uid {r['uid']} ({r['folder']})  {r['date'].astimezone(et):%a %m/%d %I:%M %p} ET\n  From: {r['from']}\n  Subject: {r['subject']}\n  Thread: {r['thread']}"
                  f"\n  Attachments: {', '.join(r['attachments']) or 'none'}\n  Relation: {r['relation']}" + (f"   Engine reading: {r['scenario']}{' (auto-eligible)' if r['auto_ok'] else ''}" if r["scenario"] else ""))
            print(textwrap.indent(r["excerpt"] or "(no text)", "  | "))
    for e in errors:
        print(f"\nCOULD NOT READ: {e}")
    return 2 if errors else 0


# -- --thread ----------------------------------------------------------------------------------------------------------------------
def save_attachments(msgs: list[an.Inbound], street: str, root: Path = ATTACH_ROOT) -> list[Path]:
    saved: list[Path] = []
    folder = root / _slug(street)
    for m in msgs:
        for a in m.attachments:
            if a.data is None or (a.inline and a.size < 25_000):
                continue
            name = re.sub(r"[^A-Za-z0-9._-]+", "_", a.filename)[:80] or "attachment"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{m.uid}_{name}"
            path.write_bytes(a.data)
            path.chmod(0o600)
            saved.append(path)
    return saved


def cmd_thread(args: argparse.Namespace) -> int:
    na, st, idx, io = _ctx()
    target = _fetch_one(io, args.mailbox, args.uid, args.folder, keep_data=True)
    msgs = io.thread_messages(args.mailbox, target, keep_data=True)
    rec = idx.relate(target)
    street = (rec or {}).get("street") or na.street_of_subject(target.subject)
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    print(f"THREAD in {args.mailbox}: {street}  ({(rec or {}).get('state') or '?'}, {(rec or {}).get('track') or 'not one of our threads'})  root {target.thread_root}\n")
    for m in msgs:
        who = "US" if m.own or m.folder == "sent" else m.sender
        print(f"--- {m.date.astimezone(et):%a %m/%d %I:%M %p} ET  {who}  [{m.folder} uid {m.uid}]  {m.subject}")
        if m.attachments:
            print("    attachments: " + ", ".join(f"{a.filename} ({a.size // 1024} KB)" for a in m.attachments))
        print(textwrap.indent(an.core_text(m.text)[:1800] or "(no text)", "    "))
    saved = save_attachments(msgs, street)
    for p in saved:
        print(f"\nsaved attachment: {p.relative_to(ROOT)}")
    v = an.classify(target, track=(rec or {}).get("track") or "deal", state=(rec or {}).get("state"))
    print(f"\nEngine reading of the message you asked for: {v.scenario}{' (auto-eligible)' if v.auto_ok else ''}; {'; '.join(v.reasons)}")
    return 0


# -- --reply / --draft --------------------------------------------------------------------------------------------------------------
def _read_body(path: str | None) -> str:
    if not path:
        raise SystemExit("--body-file is required")
    return Path(path).read_text(encoding="utf-8")


def parse_send_at(text: str) -> datetime:
    from zoneinfo import ZoneInfo
    try:
        when = datetime.strptime(text.strip(), "%Y-%m-%d %H:%M")
    except ValueError:
        raise SystemExit('--send-at wants Eastern time like "2026-11-28 08:05"') from None
    return when.replace(tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)


def cmd_reply(args: argparse.Namespace) -> int:
    na, st, idx, io = _ctx()
    inb = _fetch_one(io, args.mailbox, args.uid, args.folder)
    rec = idx.relate(inb)
    acct = io.account(args.mailbox)
    body = finalize_body(_read_body(args.body_file), state=((rec or {}).get("state") or ""), account=acct)
    if args.send_at:
        when = parse_send_at(args.send_at)
        from engine import send_lockdown
        with send_lockdown.operator():
            res = an.send_reply(inb, body, io=io, st=st, idx=idx, now=when, auto=False, dry_run=True, state=(rec or {}).get("state"))
        print(f"SCHEDULE from {args.mailbox} to {res.to} for {args.send_at} ET\nSubject: {res.subject}\n\n{res.body}\n")
        hard = [p for p in res.problems if not any(t in p for t in an.TIMING)]
        for w in res.warnings:
            print(f"WARNING: {w}")
        if hard:
            print("NOT SCHEDULED, these would refuse it at the send time:\n  - " + "\n  - ".join(hard))
            return 1
        if args.dry_run:
            print("every non-timing gate passes; nothing was scheduled (dry run)")
            return 0
        entry = an.schedule_reply(inb, res.body, when, note="mail_hub --send-at")
        print(f"SCHEDULED as #{entry['id']}: the daemon sends it on its first pass at or after {args.send_at} ET (gates are re-run then: window, 3-minute gap, do-not-contact, state gate).")
        return 0
    from engine import send_lockdown
    with send_lockdown.operator():                        # v8.2.2: the operator's own reply passes the send lockdown
        res = an.send_reply(inb, body, io=io, st=st, idx=idx, now=datetime.now(timezone.utc), auto=False, dry_run=args.dry_run, state=(rec or {}).get("state"))
    print(f"{'DRY RUN' if args.dry_run else 'REPLY'} from {args.mailbox} to {res.to}\nSubject: {res.subject}\nThread: {inb.thread_root}\n\n{res.body}\n")
    for w in res.warnings:
        print(f"WARNING: {w}")
    if res.ambiguous:
        print("UNCONFIRMED: SMTP did not say whether it went. The sender checks Gmail Sent and records it or tells you it did not. Do not send it again.")
        return 1
    if not res.ok:
        print("REFUSED:\n  - " + "\n  - ".join(res.problems))
        return 1
    print("every gate passed" + ("; nothing was sent (dry run)" if args.dry_run else f"; SENT, Message-ID {res.message_id}, logged in chat3_send_log.json"))
    return 0


_DRAFT_MARKER = re.compile(r"\b(?:Khatri Acquisitions|draft-rewrite|If you['’]d rather)\b", re.I)


def bot_draft(inbound, idx):
    """A primary-account draft needs explicit business evidence or exact thread attribution."""
    if an._PERSONAL_THREAD.search(inbound.subject) or any(x.endswith(".edu") for x in inbound.recipients):
        return False
    text = an.core_text(inbound.text)
    if _DRAFT_MARKER.search(inbound.subject) or re.search(r"\bKhatri Acquisitions\b", text, re.I):
        return True
    if _DRAFT_MARKER.search(text) and an._DEAL_SUBJECT.search(inbound.subject + " " + text):
        return True
    for recipient in inbound.recipients:
        from dataclasses import replace
        rec = idx.relate(replace(inbound, sender=recipient))
        if rec and not rec.get("ambiguous") and rec.get("to") == recipient:
            if an.message_ids(inbound) & {rec.get("message_id")} or an.subject_key(inbound.subject) == an.subject_key(rec.get("subject")):
                return True
    return False


def purge_mailbox(io, mailbox, idx, *, dry_run=False):
    """Move the selected Gmail drafts to Trash by UID, preserving unrelated messages."""
    na = io.na
    conn, _ = na.imap_connect(io.account(mailbox))
    counts = {"deleted": 0, "preserved": 0, "would_delete": 0, "errors": 0}
    try:
        folder = na._special_folder(conn, "\\Drafts", "[Gmail]/Drafts")
        trash = na._special_folder(conn, "\\Trash", "[Gmail]/Trash")
        if conn.select(f'"{folder}"', readonly=dry_run)[0] != "OK":
            raise OSError("Gmail Drafts could not be opened")
        code, page = conn.uid("SEARCH", None, "ALL")
        if code != "OK":
            raise OSError("Gmail Drafts could not be listed")
        if mailbox == "primary":
            an._ingest_external_sent(idx, mailbox, io.sent_messages(mailbox, days=45),
                                     set(io.own_addresses()), [])
        for uid in (page[0] or b"").split():
            if mailbox == "primary":
                code, record = conn.uid("FETCH", uid, "(BODY.PEEK[])")
                if code != "OK" or not record or not isinstance(record[0], tuple):
                    counts["errors"] += 1
                    counts["preserved"] += 1
                    continue
                source = an.parse_inbound(record[0][1], mailbox, "drafts", int(uid), own_addresses=io.own_addresses())
                if not bot_draft(source, idx):
                    counts["preserved"] += 1
                    continue
            if dry_run:
                counts["would_delete"] += 1
            elif conn.uid("MOVE", uid, f'"{trash}"')[0] == "OK":
                counts["deleted"] += 1
            else:
                counts["errors"] += 1
                counts["preserved"] += 1
    finally:
        import contextlib
        with contextlib.suppress(Exception):
            conn.logout()
    return counts


FLEET_MAILBOXES = ("primary", *(f"pool{i}" for i in range(1, 11)))


def cmd_purge_bot_drafts(args):
    na, _state, idx, io = _ctx()
    counts = {}
    for mailbox in FLEET_MAILBOXES:
        if mailbox not in io.accounts:
            counts[mailbox] = {"deleted": 0, "preserved": 0, "error": "mailbox not configured"}
            continue
        try:
            counts[mailbox] = purge_mailbox(io, mailbox, idx, dry_run=args.dry_run)
        except Exception as exc:
            counts[mailbox] = {"deleted": 0, "preserved": 0, "error": type(exc).__name__}
            if "auth" in str(exc).lower():
                na.mail_self(f"[SYSTEM-CRITICAL] Gmail auth failed for {mailbox}", "Draft cleanup could not authenticate.")
    print(json.dumps(counts, indent=2))
    return int(any(row.get("error") or row.get("errors") for row in counts.values()))


# -- --approvals ---------------------------------------------------------------------------------------------------------------------
def cmd_approvals(args: argparse.Namespace) -> int:
    action = (args.approvals[0] if args.approvals else "list").lower()
    ident = int(args.approvals[1]) if len(args.approvals) > 1 and args.approvals[1].isdigit() else None
    na = _na()
    if action == "list":
        items = an.load_approvals()["items"]
        shown = items if args.all else [i for i in items if i.get("status") == "pending"]
        print(f"{len(shown)} approval(s){'' if args.all else ' pending'} (mode now: {an.control()['mode']}):\n")
        for i in shown:
            print(f"#{i['id']:<4} {i['status']:<9} {i['scenario']:<20} {i.get('mode', ''):<7}{' [' + i['kind'] + ']' if i.get('kind') else ''} [{i['mailbox']}] {i.get('state') or '?'} {i.get('street') or i.get('subject')}\n      from {i['from']}   created {i.get('created')}"
                  f"{'   expires ' + i['expires'] if i.get('expires') else ''}\n      why: {'; '.join(i.get('reasons') or [])}")
            if args.all or args.full:
                print(textwrap.indent("THEIR WORDS: " + (i.get("their") or "")[:500], "      "))
                print(textwrap.indent("DRAFT: " + (i.get("body") or "(no reply drafted)"), "      "))
        return 0
    if ident is None:
        raise SystemExit(f"--approvals {action} needs an id, e.g. --approvals {action} 12")
    item = an.get_approval(ident)
    if action == "reject":
        if item.get("kind") == "escalation":
            an.update_approval(ident, status="rejected", decided=na.utc_iso(), note="acknowledged by the operator")
            print(f"#{ident} ({item['scenario']}) acknowledged; nothing was sent")
            return 0
        an.update_approval(ident, status="rejected", decided=na.utc_iso())
        print(f"#{ident} rejected; nothing was sent")
        return 0
    if action == "edit":
        folder = na.DROPS / "approvals"
        folder.mkdir(parents=True, exist_ok=True)
        if args.body_file:
            io = an.GmailIO()
            body = finalize_body(_read_body(args.body_file), state=item.get("state") or "", account=io.account(item["mailbox"]))
            an.update_approval(ident, body=body, edited=na.utc_iso())
            print(f"#{ident} draft replaced:\n\n{body}\n\n(the Gmail draft, if any, still holds the old text; send with --approvals send {ident})")
            return 0
        path = folder / f"{ident}.txt"
        path.write_text(item.get("body") or "", encoding="utf-8")
        print(f"#{ident} draft written to {path}\nEdit it, then: python scripts/mail_hub.py --approvals edit {ident} --body-file {path}\n\nCurrent draft:\n{item.get('body') or '(none)'}")
        return 0
    if action == "reprocess":
        if item.get("status") not in ("pending", "expired"):
            raise SystemExit(f"#{ident} is {item.get('status')}, not pending")
        st_ = an.load_state()
        st_["processed"] = [m for m in st_.get("processed", []) if m != item.get("message_id")]
        (st_.get("parked_drafts") or {}).pop(item.get("message_id"), None)     # v7.0b: the operator lets the engine try a parked draft again
        an.save_state(st_)
        an.update_approval(ident, status="superseded", decided=na.utc_iso(), note="reprocessed by the engine on its next pass")
        print(f"#{ident} superseded; the engine reads that message again on its next pass (mode now: {an.control()['mode']})")
        return 0
    if action == "send":
        if item.get("status") != "pending":
            raise SystemExit(f"#{ident} is {item.get('status')}, not pending")
        if item.get("kind") == "escalation" and not item.get("edited"):
            raise SystemExit(f"#{ident} is an escalation ({item['scenario']}), not a draft: nothing is sent from it. Call or write to them yourself, or write a reply first "
                             f"(--approvals edit {ident} --body-file F), or acknowledge it (--approvals reject {ident})")
        if not (item.get("body") or "").strip():
            raise SystemExit(f"#{ident} ({item['scenario']}) has no reply drafted; edit it first (--approvals edit {ident} --body-file F) or reject it")
        na_, st, idx, io = _ctx()
        inb = an.inbound_from_approval(item)
        from engine import send_lockdown
        with send_lockdown.operator():                    # v8.2.2: an approval the operator sends passes the lockdown
            res = an.send_reply(inb, item["body"], io=io, st=st, idx=idx, now=datetime.now(timezone.utc), auto=False, dry_run=args.dry_run, scenario=item["scenario"], state=item.get("state"))
        print(f"{'DRY RUN' if args.dry_run else 'SEND'} #{ident} from {item['mailbox']} to {res.to}\nSubject: {res.subject}\n\n{res.body}\n")
        for w in res.warnings:
            print(f"WARNING: {w}")
        if res.ambiguous:                                        # no longer pending: approving it again could send it twice
            an.update_approval(ident, status="unconfirmed", decided=na.utc_iso(), sent_message_id=res.message_id)
            print("UNCONFIRMED: SMTP did not say whether it went. The sender checks Gmail Sent and records it or tells you it did not. Do not send it again.")
            return 1
        if not res.ok:
            print("REFUSED:\n  - " + "\n  - ".join(res.problems))
            return 1
        if not args.dry_run:
            an.update_approval(ident, status="sent", decided=na.utc_iso(), sent_message_id=res.message_id)
        print("every gate passed" + ("; nothing was sent (dry run)" if args.dry_run else f"; SENT, Message-ID {res.message_id}"))
        return 0
    raise SystemExit("--approvals takes list | send ID | edit ID | reject ID | reprocess ID")


# -- --outbox ----------------------------------------------------------------------------------------------------------------------
def cmd_outbox(args: argparse.Namespace) -> int:
    """Every send intent that is not settled yet (with --all: the recent settled ones too). Read-only unless --reconcile looks them up in Gmail Sent now."""
    na = _na()
    if args.reconcile:
        print(f"settled {na.reconcile_outbox(na.now_et())} intent(s) against Gmail Sent")
    intents = na.outbox_load()["intents"]
    shown = intents[-30:] if args.all else [i for i in intents if i.get("status") in na.UNRESOLVED]
    print(f"{len(shown)} send intent(s){' (recent)' if args.all else ' unconfirmed'}:")
    for i in shown:
        print(f"  {i.get('created_at_utc')}  {i.get('status'):<18} {i.get('kind'):<6} {i.get('mailbox'):<8} -> {i.get('recipient')}  checks {i.get('checks', 0)}"
              + (f"  last: {i.get('last_error')}" if i.get("last_error") else ""))
    return 0


# -- --auto-qual / --auto-run ---------------------------------------------------------------------------------------------------------
def cmd_auto_qual(args: argparse.Namespace) -> int:
    choice = args.auto_qual
    if choice == "status":
        ctl = an.control()
        print(json.dumps(ctl, indent=1))
        print("shadow_approval: even a simple reply is queued for your approval (no automatic send)" if ctl["mode"] != "live"
              else "LIVE: ONE price-free discovery reply per thread goes out by itself 12-25 minutes after a clean availability reply, inside 8 AM-8 PM ET (any day)")
        return 0
    ctl = an.set_mode("live" if choice == "on" else "shadow_approval")
    print(f"auto-qual {'ON: LIVE hands-free first replies' if choice == 'on' else 'OFF: shadow_approval (queue + Gmail draft, nothing sent by itself)'}  ({ctl['set']})")
    return 0


def cmd_auto_mode(args: argparse.Namespace) -> int:
    from engine import anthropic_client as ac
    choice = args.auto_mode
    if choice == "status":
        print(json.dumps({**an.control(), "api_key_present": ac.has_key(), "budget": ac.budget_report()}, indent=1))
        return 0
    if choice == "full_autonomous":
        if not ac.has_key():
            print("REFUSED: no Anthropic API key on this machine. Run: .venv/bin/python scripts/set_anthropic_key.py")
            return 1
        try:
            proof = ac.ping(ac.SONNET)
        except ac.ApiError as exc:
            print(f"REFUSED: the live API check failed ({exc.kind or 'error'}): {ac.redact(str(exc))}")
            return 1
        print(f"live API check OK: {proof}")
    ctl = an.set_mode(choice)
    if choice == "full_autonomous" and not an.control()["llm_mode_set"]:
        an.set_llm_mode("price_free_live")                         # the operator flipping the engine on is the flip: price-free replies only; numbers need priced_live
        print("llm_mode was not chosen yet: set to price_free_live (price-free replies only; numbers need --llm-mode priced_live)")
    print(f"mode is now {ctl['mode']} ({ctl['set']}); llm_mode {an.control()['llm_mode']}")
    return 0


def cmd_llm_mode(args: argparse.Namespace) -> int:
    from engine import anthropic_client as ac
    choice = args.llm_mode
    if choice == "status":
        ctl = an.control()
        print(json.dumps({**ctl, "api_key_present": ac.has_key(), "budget": ac.budget_report()}, indent=1))
        print({"off": "OFF: the LLM engine is skipped; replies go to the approval queue as templates",
               "shadow": "SHADOW: the model runs and every decision + draft goes to the approval queue; nothing is sent by itself",
               "price_free_live": "PRICE-FREE LIVE: price-free replies (questions, net ask, pivot, backup) go by themselves in the auto states; numbers wait for you",
               "priced_live": "PRICED LIVE: numbers also go by themselves, only in MI / OH / IN / TN; final signature and EMD require APPROVE-CONTRACT"}[ctl["llm_mode"]])
        if ctl["mode"] != "full_autonomous":
            print("note: the LLM engine runs only while the control mode is full_autonomous (python scripts/mail_hub.py --auto-mode full_autonomous)")
        return 0
    if choice in ("price_free_live", "priced_live") and not ac.has_key():
        print("REFUSED: no Anthropic API key on this machine. Run: .venv/bin/python scripts/set_anthropic_key.py")
        return 1
    ctl = an.set_llm_mode(choice)
    print(f"llm_mode is now {ctl['llm_mode']} ({ctl['set']})")
    if choice != "off" and an.control()["mode"] != "full_autonomous":
        print("note: the LLM engine runs only while the control mode is full_autonomous (python scripts/mail_hub.py --auto-mode full_autonomous)")
    return 0


def cmd_live_check(_args: argparse.Namespace) -> int:
    from engine import anthropic_client as ac
    try:
        print(json.dumps(ac.ping(), indent=1))
        print(json.dumps(ac.ping(ac.SONNET), indent=1))
    except ac.ApiError as exc:
        print(f"FAILED ({exc.status} {exc.kind}): {ac.redact(str(exc))}")
        return 1
    return 0


# v8.2.4: one reply-engine pass may run at most this long (wall clock). Dec 17: a pass started at 2:04 PM hung, kept the lock, and every later pass
# skipped "another pass is running" for 30+ minutes while agent replies sat unread.
PASS_LIMIT_SECONDS = max(60, int(os.environ.get("AUTO_NEG_PASS_SECONDS", "600") or 600))
SWEEP_LIMIT_SECONDS = max(PASS_LIMIT_SECONDS, int(os.environ.get("AUTO_NEG_SWEEP_SECONDS", "2400") or 2400))
HARD_EXIT_GRACE = 30                                            # after the soft stop, the watchdog ends the process outright
STALE_GRACE = 60                                                # a holder older than its limit + this is taken over
PASS_MARKER = "--auto-run"


class PassTimeout(BaseException):
    """Raised in the main thread when a pass reaches its wall-clock limit (BaseException, so no `except Exception` swallows it)."""


def _boot_time() -> float:
    with open("/proc/stat") as fh:
        for line in fh:
            if line.startswith("btime "):
                return float(line.split()[1])
    raise OSError("no btime in /proc/stat")


def pass_processes() -> list[tuple[int, float]]:
    """Other `mail_hub.py --auto-run` processes on this machine as (pid, age in seconds). Linux /proc only; elsewhere none (no takeover)."""
    out: list[tuple[int, float]] = []
    proc = Path("/proc")
    if not proc.is_dir():
        return out
    try:
        btime, tick = _boot_time(), os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError):
        return out
    me = os.getpid()
    for entry in proc.iterdir():
        if not entry.name.isdigit() or int(entry.name) == me:
            continue
        try:
            cmd = (entry / "cmdline").read_bytes().split(b"\0")
            if not any(part.endswith(b"mail_hub.py") for part in cmd) or PASS_MARKER.encode() not in cmd:
                continue
            fields = (entry / "stat").read_text().rpartition(")")[2].split()
            started = btime + int(fields[19]) / tick                 # field 22 (starttime), counted after the "(comm)" part
        except (OSError, ValueError, IndexError):
            continue
        out.append((int(entry.name), max(0.0, time.time() - started)))
    return out


def _end_process(pid: int, wait: float = 10.0) -> bool:
    """SIGTERM the stuck pass (its whole session when it leads one: the sender starts each pass with start_new_session), then SIGKILL. True when gone."""
    try:
        target = -pid if os.getpgid(pid) == pid else pid
    except OSError:
        return True
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.kill(target, sig) if target > 0 else os.killpg(-target, sig)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if not _alive(pid):
                return True
            time.sleep(0.2)
    return False


def _alive(pid: int) -> bool:
    """True while `pid` runs. A zombie (dead, not yet reaped by the sender that started it) has already given up its lock, so it counts as gone."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    with contextlib.suppress(OSError, IndexError):
        if Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] == "Z":
            return False
    return True


def take_over_stale(limit: float, *, procs=None, end=None) -> list[int]:
    """End every other pass that has run past `limit` + STALE_GRACE seconds (it can only be hung: a pass stops itself at its limit). Returns their pids."""
    ended = []
    for pid, age in (pass_processes() if procs is None else procs):
        if age > limit + STALE_GRACE and (end or _end_process)(pid):
            ended.append(pid)
    return ended


def arm_pass_limit(limit: float, *, log=None) -> threading.Event:
    """Bound this pass to `limit` seconds of wall clock: at the limit every thread's stack goes to the log (stderr is the engine log) and PassTimeout
    is raised in the main thread, so the lock and every `with` block are released; HARD_EXIT_GRACE seconds later the process exits outright (a thread
    stuck in C code cannot be interrupted). Set the returned event when the pass is done."""
    done = threading.Event()
    with contextlib.suppress(Exception):
        faulthandler.register(signal.SIGUSR1, all_threads=True)    # `kill -USR1 <pid>` prints every stack of a live pass

    def stop(*_):
        raise PassTimeout(f"reply-engine pass passed its {int(limit)} s limit")

    in_main = threading.current_thread() is threading.main_thread()
    if in_main:
        signal.signal(signal.SIGALRM, stop)
        signal.setitimer(signal.ITIMER_REAL, limit)

    def watchdog():
        if done.wait(limit):
            return
        with contextlib.suppress(Exception):
            print(f"auto-negotiator: pass limit {int(limit)} s reached; stacks follow", file=sys.stderr, flush=True)
            faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
            (log or (lambda _m: None))(f"auto-negotiator: pass stopped at its {int(limit)} s limit")
        if not done.wait(HARD_EXIT_GRACE):
            with contextlib.suppress(Exception):
                sys.stdout.flush()
                sys.stderr.flush()
            os._exit(3)

    threading.Thread(target=watchdog, name="auto-neg-pass-limit", daemon=True).start()
    return done


def disarm_pass_limit(done: threading.Event) -> None:
    done.set()
    if threading.current_thread() is threading.main_thread():
        signal.setitimer(signal.ITIMER_REAL, 0)


def cmd_auto_run(_args: argparse.Namespace) -> int:
    na = _na()
    sweep = bool(getattr(_args, "sweep", False))
    elsewhere = na.ownership_block()
    if elsewhere:
        print(json.dumps({"skipped": elsewhere}))
        return int(sweep)
    now = na.now_et()
    limit = SWEEP_LIMIT_SECONDS if sweep else PASS_LIMIT_SECONDS
    try:
        lock = na.file_lock("auto_negotiator", timeout=60.0 if sweep else 2.0)
        lock.__enter__()
    except Exception:                                            # noqa: BLE001 - another pass is running
        ended = take_over_stale(SWEEP_LIMIT_SECONDS)            # a holder past even a sweep's limit is hung, whichever kind it is
        if not ended:
            print(json.dumps({"skipped": "another pass is running"}))
            return 1 if sweep else 0
        na.log(f"auto-negotiator: took over the lock from a hung pass (pid {', '.join(map(str, ended))})")
        try:
            lock = na.file_lock("auto_negotiator", timeout=15.0)
            lock.__enter__()
        except Exception:                                        # noqa: BLE001
            print(json.dumps({"skipped": "another pass is running"}))
            return 1 if sweep else 0
    guard = arm_pass_limit(limit, log=na.log)
    try:
        st = na.load_state()
        queue = na.load_queue()
        try:
            partners = na.load_partner_queue()
        except Exception:                                        # noqa: BLE001
            partners = []
        try:
            counts = an.run_once(now, io=an.GmailIO(), st_main=st, queue=queue, partners=partners,
                                 days=_args.days if sweep else an.LOOKBACK_DAYS, sweep=sweep, drain=sweep)
        except PassTimeout:
            na.log(f"auto-negotiator: pass stopped at its {int(limit)} s limit (the next pass carries on)")
            print(json.dumps({"stopped": "pass_limit", "limit_seconds": int(limit)}))
            return 1 if sweep else 0
    finally:
        disarm_pass_limit(guard)
        lock.__exit__(None, None, None)
    if any(v for k, v in counts.items() if k not in ("read", "matched", "already_processed", "not_human", "unmatched")):
        na.log(f"auto-negotiator: {counts}")
    if sweep:
        for mailbox in FLEET_MAILBOXES:
            counts.setdefault("mailboxes", {}).setdefault(mailbox, {"errors": 1, "actionable_waiting": None})
        complete = (not counts.get("skipped") and all(row["actionable_waiting"] == 0 and not row["errors"]
                    for row in counts["mailboxes"].values()))
        counts["complete"] = complete
    print(json.dumps(counts))
    return int(sweep and not complete)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--inbox", action="store_true")
    ap.add_argument("--unanswered", action="store_true", help="human replies on our threads with no answer for 45+ minutes, each with its reason (--json)")
    ap.add_argument("--outbox", action="store_true", help="unconfirmed send intents (--all: recent ones; --reconcile: look them up in Gmail Sent now)")
    ap.add_argument("--reconcile", action="store_true", help="with --outbox: settle against Gmail Sent now (read-only on the mailbox)")
    ap.add_argument("--thread", action="store_true")
    ap.add_argument("--reply", action="store_true")
    ap.add_argument("--purge-bot-drafts", action="store_true", help="move stale bot drafts to Trash across the fleet")
    ap.add_argument("--approvals", nargs="*", metavar="ACTION", help="list | send ID | edit ID | reject ID")
    ap.add_argument("--auto-qual", choices=("on", "off", "status"))
    ap.add_argument("--auto-run", action="store_true")
    ap.add_argument("--send-pending-offers", action="store_true", help="dispatch queued non-binding LOI letters")
    ap.add_argument("--sweep", action="store_true", help="re-scan the inbox and Spam lookback during --auto-run")
    ap.add_argument("--auto-mode", choices=("full_autonomous", "live", "shadow_approval", "status"))
    ap.add_argument("--llm-mode", choices=("off", "shadow", "price_free_live", "priced_live", "status"))
    ap.add_argument("--live-check", action="store_true")
    ap.add_argument("--telemetry-report", action="store_true", help="the immutable event ledger: reply / bounce / opt-out rates by state, script, segment, mailbox (read-only; --days N)")
    ap.add_argument("--send-at", help='with --reply: Eastern "YYYY-MM-DD HH:MM"')
    ap.add_argument("--mailbox", default="all")
    ap.add_argument("--uid", type=int)
    ap.add_argument("--folder", choices=("inbox", "spam"), default="inbox")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--body-file")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--full", action="store_true")
    args = ap.parse_args(argv)
    if args.telemetry_report:
        from engine import telemetry as tm                        # noqa: PLC0415
        print(json.dumps(tm.report(args.days), indent=1) if args.json else tm.render_report(tm.report(args.days)))
        return 0
    if args.outbox:
        return cmd_outbox(args)
    if args.inbox:
        return cmd_inbox(args)
    if args.unanswered:
        from engine import unanswered                             # noqa: PLC0415
        return unanswered.main(["--json"] if args.json else [])
    if args.purge_bot_drafts:
        return cmd_purge_bot_drafts(args)
    if args.thread or args.reply:
        if args.mailbox in ("all", "") or args.uid is None:
            raise SystemExit("--thread / --reply need --mailbox <id> and --uid <uid>")
        return cmd_thread(args) if args.thread else cmd_reply(args)
    if args.approvals is not None:
        return cmd_approvals(args)
    if args.auto_mode:
        return cmd_auto_mode(args)
    if args.llm_mode:
        return cmd_llm_mode(args)
    if args.live_check:
        return cmd_live_check(args)
    if args.auto_qual:
        return cmd_auto_qual(args)
    if args.sweep and (not args.auto_run or args.days < 1):
        ap.error("--sweep requires --auto-run and a positive --days")
    if args.auto_run:
        result = cmd_auto_run(args)
        if not args.send_pending_offers:
            return result
    else:
        result = 0
    if args.send_pending_offers:
        from engine import offer_letter
        na = _na()
        if na.ownership_block():
            return 1
        status = offer_letter.send_pending(na.now_et())
        print(json.dumps({"offer_letters": status}))
        return result or int(bool(status["errors"]))
    ap.print_help()
    return 0


def run_cli(argv: list[str] | None = None) -> int:
    code = main(argv)
    if "--auto-run" in (sys.argv[1:] if argv is None else argv):  # v8.2.4: a worker thread left hung on a socket (the fetch pool is not joined)
        sys.stdout.flush()                                        # must not keep a finished pass alive
        sys.stderr.flush()
        os._exit(int(code or 0))
    return code


if __name__ == "__main__":
    raise SystemExit(run_cli())
