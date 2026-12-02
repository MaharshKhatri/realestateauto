#!/usr/bin/env python3
"""Mail hub: read, answer and draft in ALL FIVE mailboxes (primary, pool1 .. pool4) from one CLI, with every send-time gate in force.

The Claude connector reaches only the primary Gmail. This tool uses the same IMAP / SMTP app-password logins the national sender already has (core/mail.py, .env), so a reply that
lands in a pool mailbox can be read, answered from THAT mailbox and drafted there without copying anything between inboxes. It is read-only on the mailboxes (BODY.PEEK,
INBOX / Spam selected read-only); the only writes are a sent reply (SMTP), a draft (IMAP APPEND to that mailbox's Drafts) and local files.

    python scripts/mail_hub.py --inbox [--mailbox all|primary|pool1..pool4] [--days 7] [--json]
    python scripts/mail_hub.py --thread --mailbox pool2 --uid 123 [--folder inbox|spam]       full thread text; attachments saved to data/attachments/<street>/
    python scripts/mail_hub.py --reply  --mailbox pool2 --uid 123 --body-file reply.txt [--dry-run] [--send-at "2026-11-28 08:05"]   (Eastern; the daemon sends it then)
    python scripts/mail_hub.py --draft  --mailbox pool2 --uid 123 --body-file reply.txt        a threaded draft in that mailbox's Gmail Drafts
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
import json
import re
import sys
import textwrap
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
    """The text of a reply as it will be sent: a sign-off, the postal line and the "no more" line when missing, the state's statutory lines (Indiana) and, from a
    brokerage-sounding mailbox, the principal-not-agent line. Idempotent."""
    na = _na()
    op = na.hc.operator()
    text = body.strip("\n")
    if not re.search(r"(?im)^(?:thanks|thank you|best|regards|sincerely)[,!. ]*$", text) and not text.rstrip().endswith(op.get("first") or "Maharsh"):
        text += f"\n\nThanks,\n{op.get('first') or 'Maharsh'}"
    if not na._FOOTER_ADDRESS.search(text):
        text += f"\n\n{op.get('company') or op.get('name')}, {op.get('postal')}"
    if not na._OPT_OUT.search(text):
        text += "\nIf you'd rather not hear from me, reply \"no more\"."
    text = na.ensure_state_disclosure(text, state, na.sg.LISTING_INQUIRY)
    return na.with_principal_line(text, account)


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


def cmd_draft(args: argparse.Namespace) -> int:
    na, st, idx, io = _ctx()
    inb = _fetch_one(io, args.mailbox, args.uid, args.folder)
    rec = idx.relate(inb)
    acct = io.account(args.mailbox)
    body = finalize_body(_read_body(args.body_file), state=((rec or {}).get("state") or ""), account=acct)
    msg, _mid = an.build_reply_message(inb, body, acct)
    io.append_draft(args.mailbox, msg)
    print(f"draft filed in {args.mailbox}'s Gmail Drafts: Re: {inb.subject} -> {inb.sender} (not sent; open Gmail and press Send, or use --reply)")
    return 0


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
               "priced_live": "PRICED LIVE: numbers also go by themselves, only in MI / OH / IN / TN; READY-TO-SIGN, CALL-REQUIRED, THIN-DEAL and REVIEW are always yours"}[ctl["llm_mode"]])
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


def cmd_auto_run(_args: argparse.Namespace) -> int:
    na = _na()
    elsewhere = na.ownership_block()
    if elsewhere:
        print(json.dumps({"skipped": elsewhere}))
        return 0
    now = na.now_et()
    start = now.replace(hour=na.POLL_START[0], minute=na.POLL_START[1], second=0, microsecond=0)
    end = now.replace(hour=na.POLL_END[0], minute=na.POLL_END[1], second=0, microsecond=0)
    if not start <= now < end:
        print(json.dumps({"skipped": "outside 8 AM-9 PM ET"}))
        return 0
    try:
        lock = na.file_lock("auto_negotiator", timeout=2.0)
        lock.__enter__()
    except Exception:                                            # noqa: BLE001 - another pass is running
        print(json.dumps({"skipped": "another pass is running"}))
        return 0
    try:
        st = na.load_state()
        queue = na.load_queue()
        try:
            partners = na.load_partner_queue()
        except Exception:                                        # noqa: BLE001
            partners = []
        counts = an.run_once(datetime.now(timezone.utc), io=an.GmailIO(), st_main=st, queue=queue, partners=partners)
    finally:
        lock.__exit__(None, None, None)
    if any(v for k, v in counts.items() if k not in ("read", "matched", "already_processed", "not_human", "unmatched")):
        na.log(f"auto-negotiator: {counts}")
    print(json.dumps(counts))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--inbox", action="store_true")
    ap.add_argument("--outbox", action="store_true", help="unconfirmed send intents (--all: recent ones; --reconcile: look them up in Gmail Sent now)")
    ap.add_argument("--reconcile", action="store_true", help="with --outbox: settle against Gmail Sent now (read-only on the mailbox)")
    ap.add_argument("--thread", action="store_true")
    ap.add_argument("--reply", action="store_true")
    ap.add_argument("--draft", action="store_true")
    ap.add_argument("--approvals", nargs="*", metavar="ACTION", help="list | send ID | edit ID | reject ID")
    ap.add_argument("--auto-qual", choices=("on", "off", "status"))
    ap.add_argument("--auto-run", action="store_true")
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
    if args.thread or args.reply or args.draft:
        if args.mailbox in ("all", "") or args.uid is None:
            raise SystemExit("--thread / --reply / --draft need --mailbox <id> and --uid <uid>")
        return cmd_thread(args) if args.thread else cmd_reply(args) if args.reply else cmd_draft(args)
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
    if args.auto_run:
        return cmd_auto_run(args)
    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
