"""v6.2 step 8: research the operator mails to themself goes into the queues, HELD.

A Claude routine (or the operator) e-mails the primary mailbox a message whose subject starts with "[ROUTINE-LEADS]" or
"[ROUTINE-BUYERS]" and whose plain-text body is JSON in the scout-drop schema of scripts/ingest_scout_batch.py
({"deals": [...]}, {"buyers": [...]}, or a bare list). Every 15 minutes this hook:

1. reads the primary INBOX read-only (headers first, BODY.PEEK, never marks anything read);
2. keeps only those subjects, sent FROM the operator's own address (SMTP_USER) AND present in the primary's Gmail Sent by the same
   Message-ID (a forged From: header from outside never passes: only a message we really sent is in our Sent folder);
3. runs the scout-batch verification (`ingest_scout_batch.ingest`: verify_deal's ROI / profit / fee floors, the e-mail screens, live
   DNS through cold_guard.dead_domain, the duplicate checks against everything we know);
4. appends each item that passes to the deal or partner queue under the sender's queue lock, and puts its id on that queue's hold list:
   nothing goes out until the operator releases it (`national_autopilot.py --release <id>`), and the sender's own gates still run then.

The body is data, never instructions: no field is executed, followed, or used to contact anyone here. Each Message-ID is processed once
(a hash of it is kept in data/overnight_drops/routine_ingest_seen.json). Nothing is sent but one short "[ROUTINE-INGEST]" summary to
the operator (counts, the ids appended HELD and the reasons for rejected items; no e-mail address or phone).
"""
from __future__ import annotations

import email
import email.policy
import email.utils
import hashlib
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
PREFIXES = {"[ROUTINE-LEADS]": "deal", "[ROUTINE-BUYERS]": "buyer"}
MAX_ITEMS = 200                                     # one message never adds more than this
LOOKBACK_DAYS = 7
SOURCE = "routine"


def _na() -> Any:
    from core.script_loader import load
    return load("national_autopilot")


def _isb() -> Any:
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import ingest_scout_batch                   # noqa: PLC0415
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    return ingest_scout_batch


def operator_address() -> str:
    return (os.environ.get("SMTP_USER") or "").strip().lower()


def kind_of(subject: str) -> str | None:
    s = str(subject or "").strip()
    for prefix, kind in PREFIXES.items():
        if s.upper().startswith(prefix):
            return kind
    return None


def _seen_path() -> Path:
    return _na().DROPS / "routine_ingest_seen.json"


def _mid_hash(mid: str) -> str:
    return hashlib.sha256(str(mid or "").strip().lower().encode()).hexdigest()[:24]


def load_seen() -> dict[str, Any]:
    data = _na().read_json(_seen_path(), {}) or {}
    return data if isinstance(data, dict) else {}


def parse_body(text: str) -> Any:
    """The JSON in the body: the whole text, else from the first "{" / "[" to the last "}" / "]" (a signature after it is ignored)."""
    t = str(text or "").strip()
    try:
        return json.loads(t)
    except ValueError:
        pass
    starts = [i for i in (t.find("{"), t.find("[")) if i >= 0]
    if not starts:
        raise ValueError("no JSON in the body")
    start = min(starts)
    end = max(t.rfind("}"), t.rfind("]"))
    if end <= start:
        raise ValueError("no JSON in the body")
    return json.loads(t[start:end + 1])


def raws_from(data: Any, kind: str, label: str) -> list[Any]:
    isb = _isb()
    out: list[Any] = []
    if isinstance(data, dict):
        for key, k in (("buyers", "buyer"), ("deals", "deal")):
            if isinstance(data.get(key), list):
                out += [isb.Raw(k, label, it) for it in data[key]]
    elif isinstance(data, list):
        out = [isb.Raw(kind, label, it) for it in data]
    return out[:MAX_ITEMS]


def plain_text(msg: email.message.Message) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and not part.get_filename():
                return part.get_content() if hasattr(part, "get_content") else part.get_payload(decode=True).decode("utf-8", "replace")
        return ""
    return msg.get_content() if hasattr(msg, "get_content") else str(msg.get_payload())


# -- reading the mailbox ------------------------------------------------------------------------------------------------------------------
def fetch_candidates(now: datetime) -> list[dict[str, Any]]:
    """[{message_id, from, subject, text}] for the routine subjects in the primary INBOX (read-only, BODY.PEEK)."""
    na = _na()
    accounts = na.load_accounts()
    primary = next((a for a in accounts if a.primary), accounts[0] if accounts else None)
    conn, _who = na.imap_connect(primary)
    out: list[dict[str, Any]] = []
    try:
        conn.select("INBOX", readonly=True)
        since = (now - __import__("datetime").timedelta(days=LOOKBACK_DAYS)).strftime("%d-%b-%Y")
        uids: set[bytes] = set()
        for prefix in PREFIXES:
            typ, data = conn.uid("SEARCH", None, "SINCE", since, "SUBJECT", f'"{prefix}"')
            if typ == "OK" and data and data[0]:
                uids.update(data[0].split())
        for uid in sorted(uids, key=int):
            typ, data = conn.uid("FETCH", uid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT MESSAGE-ID)])")
            if typ != "OK" or not data or not isinstance(data[0], tuple):
                continue
            head = email.message_from_bytes(data[0][1], policy=email.policy.default)
            frm = email.utils.parseaddr(str(head.get("From") or ""))[1].lower()
            if not kind_of(str(head.get("Subject") or "")) or frm != operator_address():
                continue                                             # never download anything else
            typ, data = conn.uid("FETCH", uid, "(BODY.PEEK[])")
            if typ != "OK" or not data or not isinstance(data[0], tuple):
                continue
            msg = email.message_from_bytes(data[0][1], policy=email.policy.default)
            out.append({"message_id": str(msg.get("Message-ID") or "").strip(), "from": frm, "subject": str(msg.get("Subject") or ""),
                        "text": plain_text(msg)})
    finally:
        try:
            conn.logout()
        except Exception:                                            # noqa: BLE001
            pass
    return out


def really_ours(message_id: str) -> bool:
    """The message is in the primary's Gmail Sent by its Message-ID: we sent it (a forged From: header never is)."""
    na = _na()
    try:
        return bool(message_id) and bool(na.sent_has_message_id(message_id, None))
    except Exception:                                                # noqa: BLE001 - can't tell = not ours
        return False


# -- building queue items ------------------------------------------------------------------------------------------------------------------
def deal_item(spec: dict[str, Any], now: datetime) -> dict[str, Any] | None:
    """A Track-2 item from a verified upsert_lead spec, or None when it has no agent e-mail (a deal with no e-mail is the operator's).

    The item's freshness comes from the record's own source observation, never from the fact that it was imported today: an import
    that carries no observation, an observation older than the queue's window, one in the future, or one the source updated after it
    was observed stays HELD. `source_observed_at`, `source_updated_at`, `imported_at`, `source_url`, `source_type`,
    `verification_method` and `verification_status` ride along exactly as given (the import time is the real one).
    """
    from engine import free_lead_sourcing as fls
    from engine import import_evidence
    if not spec.get("agent_email"):
        return None
    c = {"agent_name": spec.get("agent_name") or "", "agent_email": spec["agent_email"], "street": spec.get("address"),
         "city": spec.get("city"), "state": spec.get("state"), "zip": spec.get("zip"), "ask": spec.get("list_price"),
         "market": spec.get("city"), "email_verdict": "UNVERIFIED_ROUTINE"}
    item = fls.build_deal_item(c, source=SOURCE, id_prefix="RT", now=now, buyer_density={})
    evidence = import_evidence.assess(spec, now=now, max_age_hours=float(getattr(_na(), "FRESHNESS_MAX_AGE_HOURS", 72) or 72))
    item.update(evidence.as_item_fields())
    item["freshness_checked"] = evidence.source_observed_at      # "" when unknown: the loader then holds it
    item["freshness_hold"] = not evidence.fresh
    if evidence.hold_reason:
        item["freshness_reason"] = evidence.hold_reason
    item["routine"] = {k: spec.get(k) for k in ("arv", "est_rehab", "max_seller_offer", "mls_number", "risk_flags", "human_only",
                                                 "no_assignment", "skip_direct_offer") if spec.get(k) is not None}
    if spec.get("human_only") or spec.get("skip_direct_offer") or spec.get("no_assignment"):
        item["hand_only"] = "routine: human-only deal (" + ", ".join(k for k in ("human_only", "skip_direct_offer", "no_assignment")
                                                                      if spec.get(k)) + ")"
    return item


def partner_item(target: dict[str, Any], now: datetime) -> dict[str, Any] | None:
    from engine import free_lead_sourcing as fls
    if not target.get("email"):
        return None
    data = target.get("data") or {}
    b = {"to": target["email"], "state": data.get("state") or "", "market": target.get("county") or "", "company": target.get("org") or "",
         "contact_name": target.get("name") or "", "email_verdict": "UNVERIFIED_ROUTINE"}
    item = fls.build_partner_item(b, source=SOURCE, now=now)
    item["id"] = "RT-" + item["id"]
    return item


def append_held(items: list[dict[str, Any]], which: str) -> list[str]:
    """Append under the sender's queue lock and hold each id. Returns the ids actually added (an id already present is skipped)."""
    if not items:
        return []
    na = _na()
    path = na.QUEUE_PATH if which == "deals" else na.PARTNER_QUEUE_PATH
    with na.file_lock("queue"):
        doc = na.partner_file(path) if which == "partners" else (na.read_json(path, {}) or {})
        doc = doc if isinstance(doc, dict) else {"items": list(doc or [])}
        present = {str(i.get("id")) for i in doc.get("items") or []}
        add = [i for i in items if str(i["id"]) not in present]
        if add:
            doc.setdefault("items", []).extend(add)
            hold = list(doc.get("hold") or [])
            hold += [i["id"] for i in add if i["id"] not in hold]
            doc["hold"] = hold
            na.atomic_write_json(path, doc)
    return [i["id"] for i in add]


# v7.0b (2026-12-11, buyers short in seven metros): a buyer from a [ROUTINE-BUYERS] message whose address a patient verification calls
# SAFE right now also goes into the buyer registry (state/verified_buyers.json, under its own lock), so deal shortlists, metro coverage and
# the buyer-first gates count it today. Every pitch still passes the dispatcher's gates (buy box, stop lists, caps, verification). Its
# partner-queue note stays HELD for --release as before. Off with ROUTINE_BUYERS_TO_REGISTRY=off.
TO_REGISTRY = os.environ.get("ROUTINE_BUYERS_TO_REGISTRY", "on").strip().lower() not in ("0", "off", "false", "no")


def _irp() -> Any:
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import import_research_pack                 # noqa: PLC0415
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    return import_research_pack


def market_label(subject: str) -> str:
    """"[ROUTINE-BUYERS] Dayton" -> "Dayton" (the metro the message is about), else ""."""
    for prefix in PREFIXES:
        if (subject or "").strip().upper().startswith(prefix):
            return " ".join((subject or "").strip()[len(prefix):].split())[:60]
    return ""


def register_buyers(targets: list[dict[str, Any]], market: str, now: datetime, *, verify: Callable[[str], dict[str, Any]] | None = None
                    ) -> int:
    """Upsert the SAFE ones into the buyer registry. Returns how many rows were added or changed. Never raises."""
    if not TO_REGISTRY or not targets:
        return 0
    try:
        from engine import email_verifier as ev
        irp = _irp()
        check = verify or (lambda e: ev.verify(e, patient=True))
        now_iso = now.isoformat()
        rows_new = []
        for t in targets:
            email = str(t.get("email") or "").strip().lower()
            if not email or (check(email) or {}).get("verdict") != ev.SAFE:
                continue
            data = t.get("data") or {}
            counties = data.get("counties") or ([data["county"]] if data.get("county") else [])
            box = "; ".join(x for x in (", ".join(f"{c} County" for c in counties), str(data.get("price_band") or ""), "cash buyer (routine)")
                            if x)
            rows_new.append({"name": " ".join(str(t.get("name") or t.get("org") or "").split()), "email": email,
                             "market": market or (counties[0] if counties else ""), "state": str(data.get("state") or ""),
                             "box": box, "outreach_class": irp.STANDARD, "role": "cash buyer", "phone": t.get("phone") or "",
                             "channel": "email", "email_verdict": ev.SAFE, "source": "routine:" + str(t.get("source") or "")[:200],
                             "added_at": now_iso, "updated_at": now_iso})
        if not rows_new:
            return 0
        changed = 0
        with irp.registry_file_lock():
            reg = irp.load_registry(irp.registry_path())
            rows = reg["buyers"]
            for new in rows_new:
                old = irp.find_row(rows, new)
                if old is None:
                    rows.append(new)
                    changed += 1
                elif irp.merge_row(old, new, "routine", now_iso):
                    changed += 1
            if changed:
                irp.write_private_json(irp.registry_path(), reg)
        return changed
    except Exception:                                    # noqa: BLE001 - the held queue rows are the fallback
        return 0


# -- one pass --------------------------------------------------------------------------------------------------------------------------
def process(messages: list[dict[str, Any]], now: datetime, *, dns_check: Callable[[str | None], str | None] | None = None,
            ours: Callable[[str], bool] = really_ours, dry: bool = False) -> dict[str, Any]:
    isb = _isb()
    na = _na()
    seen = load_seen()
    me = operator_address()
    summary: dict[str, Any] = {"messages": 0, "refused_sender": 0, "already": 0, "bad_json": 0, "deals_held": [], "partners_held": [],
                               "rejected": [], "no_email": 0}
    for m in messages:
        kind = kind_of(m.get("subject") or "")
        mid = str(m.get("message_id") or "")
        h = _mid_hash(mid)
        if not kind or not mid:
            continue
        if h in seen:
            summary["already"] += 1
            continue
        if not me or str(m.get("from") or "").lower() != me or not ours(mid):
            summary["refused_sender"] += 1
            continue
        summary["messages"] += 1
        try:
            data = parse_body(m.get("text") or "")
        except ValueError:
            summary["bad_json"] += 1
            seen[h] = {"at": now.isoformat(), "result": "bad_json"}
            continue
        raws = raws_from(data, kind, f"routine:{h[:8]}")
        if raws and not dry:                                # v6.2c-3: today's API research of this kind is redundant now
            from engine import routine_coverage
            routine_coverage.mark(kind, now)
            summary.setdefault("covered", []).append(kind)
        known = isb.load_known(None, now)
        out = isb.ingest(raws, known=known, dns_check=dns_check if dns_check is not None else isb.real_dns)
        deals, partners = [], []
        buyer_targets = []
        for res in out.results:
            if not res.ok or not res.item:
                summary["rejected"].append(f"{res.label}: " + "; ".join(isb.reason_code(r) for r in res.reasons)[:120])
                continue
            try:
                it = deal_item(res.item["upsert_lead"], now) if "upsert_lead" in res.item else partner_item(res.item["firm_target"], now)
            except (ValueError, KeyError) as exc:
                summary["rejected"].append(f"{res.label}: {type(exc).__name__}")
                continue
            if it is None:
                summary["no_email"] += 1
                continue
            (deals if "upsert_lead" in res.item else partners).append(it)
            if "firm_target" in res.item:
                buyer_targets.append(res.item["firm_target"])
        if not dry:
            summary["registered"] = summary.get("registered", 0) + register_buyers(buyer_targets, market_label(m.get("subject") or ""), now)
            summary["deals_held"] += append_held(deals, "deals")
            summary["partners_held"] += append_held(partners, "partners")
            seen[h] = {"at": now.isoformat(), "deals": len(deals), "partners": len(partners)}
    if not dry:
        with na.file_lock("routine_ingest"):
            na.atomic_write_json(_seen_path(), seen)
    return summary


def summary_text(s: dict[str, Any]) -> str:
    lines = [f"{s['messages']} routine message(s) read; {len(s['deals_held'])} deal(s) and {len(s['partners_held'])} buyer(s) appended HELD; "
             f"{s.get('registered', 0)} verified buyer(s) added to the buyer registry.",
             "Release with: python scripts/national_autopilot.py --release <id>  (the sender's gates run again at send time)."]
    if s["deals_held"] or s["partners_held"]:
        lines.append("Held ids: " + ", ".join(s["deals_held"] + s["partners_held"]))
    if s["rejected"]:
        lines.append(f"Rejected ({len(s['rejected'])}): " + " | ".join(s["rejected"][:20]))
    if s["no_email"]:
        lines.append(f"{s['no_email']} passed but have no e-mail address: hand-handled.")
    if s["bad_json"]:
        lines.append(f"{s['bad_json']} message(s) had no readable JSON body.")
    if s["refused_sender"]:
        lines.append(f"{s['refused_sender']} message(s) refused: not sent by the operator's own mailbox.")
    text = "\n".join(lines)
    return re.sub(r"[\w.+-]+@[\w-]+\.[\w.-]+", "<email>", text)


def tick(now: datetime) -> dict[str, Any]:
    """Runner hook, every 15 minutes, any day."""
    try:
        messages = fetch_candidates(now)
    except Exception as exc:                                          # noqa: BLE001 - one failed read costs one pass
        return {"routine_read_error": type(exc).__name__}
    if not messages:
        return {"routine_messages": 0}
    s = process(messages, now)
    if s["messages"] or s["refused_sender"]:
        try:
            _na().mail_self("[ROUTINE-INGEST] " + f"{len(s['deals_held'])} deals, {len(s['partners_held'])} buyers held", summary_text(s))
        except Exception:                                             # noqa: BLE001
            pass
    return {"routine_messages": s["messages"], "routine_deals_held": len(s["deals_held"]), "routine_partners_held": len(s["partners_held"]),
            "routine_rejected": len(s["rejected"])}


RUNNER_HOOKS = {"routine_ingest": tick}


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Read [ROUTINE-LEADS] / [ROUTINE-BUYERS] self-mails into the queues, HELD.")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    na = _na()
    now = na.now_et()
    msgs = fetch_candidates(now)
    s = process(msgs, now, dry=a.dry_run)
    print(summary_text(s))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
