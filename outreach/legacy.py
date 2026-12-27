"""Read-only legacy evidence adapters. Accept standalone SQLite backup copies."""

import hashlib
import json
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path


def point(channel, raw):
    if not isinstance(raw, str):
        raise TypeError("Missing identity")
    raw = raw.strip().lower()
    if channel == "sms":
        if not re.fullmatch(r"\+?[\d() .-]+", raw):
            raise ValueError("Invalid NANP address")
        digits = re.sub("[^0-9]", "", raw)
        if len(digits) == 11 and digits[0] == "1":
            digits = digits[1:]
        if not re.fullmatch("[2-9][0-9]{2}[2-9][0-9]{6}", digits):
            raise ValueError("Invalid NANP address")
        return "+1" + digits
    if channel != "email" or not re.fullmatch(r"[^@\s<>]+@[a-z0-9.-]+\.[a-z]+", raw):
        raise ValueError("Invalid email")
    user, domain = raw.split("@")
    if domain in {"googlemail.com", "gmail.com"}:
        user = user.split("+")[0].replace(".", "")
        domain = "gmail.com"
    if not user:
        raise ValueError("Empty local part")
    return user + "@" + domain


@contextmanager
def snapshot(path):
    path = Path(path).resolve(strict=True)
    if any(Path(str(path) + s).exists() for s in ("-wal", "-shm", "-journal")):
        raise ValueError("Use a consistent standalone SQLite backup")
    con = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA trusted_schema=OFF")
        con.execute("PRAGMA query_only=ON")
        if con.execute("PRAGMA quick_check").fetchall()[0][0] != "ok":
            raise ValueError("Invalid snapshot")
        yield con
    finally:
        con.close()


def normalized(raw):
    try:
        return point("sms", raw)
    except (ValueError, TypeError):
        return None


def digest(*fields):
    return hashlib.sha256(
        json.dumps(
            fields, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def cluster(errors):
    text = " ".join(x or "" for x in errors).lower()
    codes = sorted(set(re.findall(r"\b[14]\d{4}\b", text)))
    if codes:
        return ",".join(codes)
    if "backfill" in text:
        return "backfill"
    if "ssl" in text and "tim" in text:
        return "ssl_timeout"
    if "timeout" in text or "timed out" in text:
        return "timeout"
    if "409" in text and "region" in text:
        return "region_conflict"
    return "unknown"


def consent_status(db, as_of):
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='consent' AND type='table'"
    ).fetchone():
        return {"status": "unavailable"}
    counts = Counter()
    for row in db.execute(
        "SELECT sms_permitted,session_until,business_line FROM consent"
    ):
        counts["total"] += 1
        if row["sms_permitted"] != 1:
            continue
        counts["flagged"] += 1
        if row["business_line"] != 1:
            counts["flagged_not_business"] += 1
        if not row["session_until"]:
            counts["missing_expiry"] += 1
            continue
        try:
            until = datetime.fromisoformat(row["session_until"])
            if until.tzinfo is None:
                raise ValueError()
            counts["expired" if until.timestamp() <= as_of else "unexpired"] += 1
        except (ValueError, TypeError):
            counts["ambiguous_expiry"] += 1
    return {
        "status": "counts_only",
        "as_of": as_of,
        "counts": dict(counts),
        "live_send_permitted": False,
    }


def reconcile(path, *, as_of=None):
    """One disposition per outbound, plus unmatched desk and receipt evidence.

    A provider ID never joins to a different destination. An unlinked final
    receipt is evidence of a discrepancy, not another submission.
    """
    with snapshot(path) as db:
        consent = consent_status(
            db, int(datetime.now(UTC).timestamp()) if as_of is None else as_of
        )
        out = list(
            db.execute(
                "SELECT idempotency_key,to_phone,from_phone,provider_message_id,status,created_at,error FROM outbound"
            )
        )
        desk = list(
            db.execute(
                "SELECT id,phone,from_number,provider_id,status,parts FROM desk_sms"
            )
        )
        receipts = list(
            db.execute("SELECT provider_id,phone,status,errors FROM desk_sms_receipt")
        )
        attempts = {}
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='desk_sms_attempt' AND type='table'"
        ).fetchone():
            attempts = dict(db.execute("SELECT id,errors FROM desk_sms_attempt"))
    by_id = {r["id"]: r for r in desk}
    by_provider = defaultdict(list)
    by_receipt = defaultdict(list)

    def pair(r):
        return (r["provider_id"], normalized(r["phone"]))

    for r in desk:
        if r["provider_id"] and pair(r)[1]:
            by_provider[pair(r)].append(r)
    for r in receipts:
        if all(pair(r)):
            by_receipt[pair(r)].append(r)
    candidates = []
    for o in out:
        dest = normalized(o["to_phone"])
        src = normalized(o["from_phone"])
        pid = o["provider_message_id"]
        d = by_id.get(o["idempotency_key"])
        conflict = not dest or not src or not o["idempotency_key"]
        matches = by_provider.get((pid, dest), [])
        if len(matches) > 1 or (d and matches and d["id"] != matches[0]["id"]):
            conflict = True
        if d is None and len(matches) == 1:
            d = matches[0]
        if d:
            if (
                normalized(d["phone"]) != dest
                or normalized(d["from_number"]) != src
                or (pid and d["provider_id"] and pid != d["provider_id"])
            ):
                conflict = True
            if not conflict:
                pid = pid or d["provider_id"]
        related = by_receipt.get((pid, dest), [])
        if len(related) > 1:
            conflict = True
        candidates.append(
            (o, d, pid, dest, related[0] if len(related) == 1 else None, conflict)
        )
    usages = Counter((pid, dest) for _, _, pid, dest, _, _ in candidates if pid)
    desk_uses = Counter(d["id"] for _, d, *_ in candidates if d)
    touched = set()
    linked = set()
    rows = []
    failures = Counter()
    final = {"delivered", "sending_failed", "delivery_failed"}
    for o, d, pid, dest, rec, conflict in candidates:
        stated = o["status"]
        if (pid and usages[pid, dest] > 1) or (d and desk_uses[d["id"]] > 1):
            conflict = True
        ds = d["status"] if d else None
        rs = rec["status"] if rec else None
        if ds in final and rs in final and ds != rs:
            conflict = True
        if (rs == "delivered" or ds == "delivered") and (
            stated == "failed" or ds == "rejected"
        ):
            conflict = True
        if stated == "reserved" and (ds in final or rs in final):
            conflict = True
        if stated == "sent" and ds == "rejected":
            conflict = True
        if conflict:
            decision = "conflict_review"
        elif rs in final:
            decision = "receipt_" + rs
        elif ds in final:
            decision = "desk_only_" + ds + "_review"
        elif stated == "unknown":
            decision = "lookup_required" if pid else "unknown_no_id"
        elif stated == "reserved":
            decision = "reservation_review"
        elif stated == "failed":
            decision = "reported_failed"
        elif stated == "sent":
            decision = "delivery_unconfirmed"
        else:
            decision = "state_review"
        if not conflict:
            if d:
                touched.add(d["id"])
            if rec:
                linked.add(pair(rec))
        code = cluster(
            [
                o["error"],
                attempts.get(d["id"]) if d and not conflict else None,
                rec["errors"] if rec and not conflict else None,
            ]
        )
        day = (o["created_at"] or "")[:10]
        if not re.fullmatch(r"\d{4}-\d\d-\d\d", day):
            day = "unknown"
        parts = d["parts"] if d and not conflict else None
        if stated == "failed":
            failures[code, day, parts] += 1
        rows.append(
            {
                "outbound_ref": digest("outbound", o["idempotency_key"]),
                "state": stated,
                "desk": ds,
                "desk_ref": digest("desk", d["id"]) if d else None,
                "receipt_ref": digest("receipt", rec["provider_id"], rec["phone"])
                if rec
                else None,
                "receipt": rs,
                "disposition": decision,
                "cluster": code,
                "provider_id_available": bool(pid),
                "retry_permitted": False,
            }
        )
    unmatched_desk = [
        {"ref": digest("desk", r["id"]), "status": r["status"]}
        for r in desk
        if r["id"] not in touched
    ]
    unmatched_receipts = [
        {"ref": digest("receipt", r["provider_id"], r["phone"]), "status": r["status"]}
        for r in receipts
        if pair(r) not in linked
    ]
    return {
        "consent": consent,
        "outbound": dict(Counter(o["status"] for o in out)),
        "desk": dict(Counter(d["status"] for d in desk)),
        "receipts": dict(Counter(r["status"] for r in receipts)),
        "dispositions": dict(Counter(r["disposition"] for r in rows)),
        "failure_groups": [
            {"code": c, "day": d, "parts": p, "count": n}
            for (c, d, p), n in failures.items()
        ],
        "unavailable_dimensions": [
            "market",
            "carrier",
            "historical_registration",
            "line_type",
            "message_content",
        ],
        "unlinked_desk": unmatched_desk,
        "unlinked_receipts": unmatched_receipts,
        "rows": rows,
        "live_send_permitted": False,
    }


def restrictions(
    *, sms=None, commercial=None, state=None, dnc=None, highwater=None, register=None
):
    """Yield (kind, target, reason, source, expires). Never auto-lift an earlier stop."""
    if sms:
        with snapshot(sms) as db:
            for r in db.execute("SELECT phone FROM dnc"):
                yield "sms", point("sms", r[0]), "dnc", "sms.dnc", None
    if commercial:
        with snapshot(commercial) as db:
            for r in db.execute("SELECT phone FROM dnc_entries"):
                yield "sms", point("sms", r[0]), "dnc", "dnc_entries", None

    def emails(seq, reason, source):
        if not isinstance(seq, (list, dict)):
            raise TypeError("Expected email register")
        for e in seq:
            if e.strip().startswith("@"):
                domain = point("email", "x" + e.strip()).split("@")[1]
                yield "domain", domain, reason, source, None
            else:
                yield "email", point("email", e), reason, source, None

    for name, path in [("state", state), ("highwater", highwater), ("dnc", dnc)]:
        if not path:
            continue
        data = json.loads(Path(path).read_text())
        if name == "dnc":
            yield from emails(
                data if isinstance(data, list) else data["emails"], "stop", name
            )
            continue
        if not isinstance(data, dict) or not any(
            k in data
            for k in ("do_not_contact", "bounced", "do_not_contact_phones", "backoff")
        ):
            raise ValueError("Unknown sender state shape")
        yield from emails(data.get("do_not_contact", []), "stop", name)
        yield from emails(data.get("bounced", {}), "bounce_hold", name)
        for p in data.get("do_not_contact_phones", []):
            yield "sms", point("sms", p), "dnc", name, None
        for e, until in data.get("backoff", {}).items():
            dt = datetime.fromisoformat(until)
            if dt.tzinfo is None:
                raise ValueError("Ambiguous time")
            yield (
                "email",
                point("email", e),
                "backoff",
                name,
                int(dt.astimezone(UTC).timestamp()),
            )
    if register:
        for line in Path(register).read_text().splitlines():
            item = json.loads(line)
            kind, value = item["kind"], item["value"]
            if kind in {"sms", "email"}:
                value = point(kind, value)
            elif (
                kind not in {"party", "organization", "transaction", "domain"}
                or not isinstance(value, str)
                or not value.strip()
            ):
                raise ValueError("Invalid restricted entity")
            if not item["evidence_id"] or not item["reason"]:
                raise ValueError("Missing restriction evidence")
            yield (
                kind,
                value.strip().casefold(),
                item["reason"],
                "register/" + item["evidence_id"],
                None,
            )
