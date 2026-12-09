"""Token-gated, read-only view of the live acquisitions desk."""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
from html import escape
import hmac
import logging
import os
import sqlite3

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from engine import deal_ledger, desk_state, priority_directives, sms_copy, sms_transport

HEADERS = {
    "Cache-Control": "no-store, private",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'",
    "X-Robots-Tag": "noindex, nofollow",
}


def _allowed(request):
    expected = os.getenv("DESK_VIEW_TOKEN", "").strip()
    token = request.query_params.get("token")
    if token is None:
        scheme, _, value = request.headers.get("authorization", "").partition(" ")
        token = value if scheme.lower() == "bearer" else ""
    return bool(expected and hmac.compare_digest(expected.encode(), token.encode()))


def _deals():
    rows = deal_ledger.doc().get("deals", {})
    return rows if isinstance(rows, dict) else {row["id"]: row for row in rows}


def _sms(gateway, deals, now):
    result = {"threads": [], "delivery": {}, "segments_today": {}, "carrier_brake": {},
              "queued": 0, "mode": sms_transport.mode()}
    path = (gateway.config.state_dir / "sms_compliance.db").resolve()
    if not path.exists():
        return result
    threads = defaultdict(list)
    entities = defaultdict(list)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)) as con:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only=ON")
        con.execute("BEGIN")
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for row in con.execute(
            "SELECT from_phone, to_phone, text, received_at, handoff_status FROM inbound WHERE provider='telnyx'"
        ):
            threads[row["from_phone"], row["to_phone"]].append({
                "direction": "in", "text": row["text"], "at": row["received_at"], "status": row["handoff_status"],
            })
        has_desk_attempts = {"desk_sms", "desk_sms_attempt"} <= tables
        join = "LEFT JOIN desk_sms d ON h.id=d.id" if has_desk_attempts else ""
        delivery = "COALESCE(d.status,o.status)" if has_desk_attempts else "o.status"
        parts = "d.parts" if has_desk_attempts else "NULL"
        for row in con.execute(f"""
            SELECT h.phone, h.sender, h.body, h.at, {delivery} AS status, {parts} AS parts
            FROM sms_history h JOIN outbound o ON h.id=o.idempotency_key {join}
            WHERE o.provider='telnyx' OR o.provider IS NULL
        """):
            threads[row["phone"], row["sender"]].append({
                "direction": "out", "text": row["body"], "at": row["at"], "status": row["status"],
                "segments": row["parts"] or sms_copy.segments(row["body"]),
            })
        if "phone_entities" in tables:
            for row in con.execute("SELECT phone, deal, role FROM phone_entities"):
                if deal := deals.get(row["deal"]):
                    entities[row["phone"]].append({**_deal_card(deal), "role": row["role"]})
        if has_desk_attempts:
            result["delivery"] = dict(con.execute("SELECT status, COUNT(*) FROM desk_sms GROUP BY status"))
            day = now.astimezone(sms_transport.ET).date().isoformat()
            result["segments_today"] = dict(con.execute(
                "SELECT COALESCE(a.lane,'cold'), SUM(d.parts) FROM desk_sms d "
                "LEFT JOIN desk_sms_attempt a USING(id) WHERE d.day=? GROUP BY 1", (day,)
            ))
            campaign = desk_state.read(path.with_name("telnyx_campaign.json"), {})
            senders = {row[0] for row in con.execute("SELECT DISTINCT from_number FROM desk_sms")}
            senders.update(sms_transport.pool_numbers(campaign))
            result["carrier_brake"] = {sender: sms_transport.carrier_brake(con, sender, now) for sender in sorted(senders)}
            result["queued"] = con.execute("SELECT COUNT(*) FROM desk_sms WHERE status='queued'").fetchone()[0]
        else:
            result["delivery"] = dict(con.execute("SELECT status, COUNT(*) FROM outbound WHERE provider='telnyx' GROUP BY status"))
        result["queued"] += con.execute("SELECT COUNT(*) FROM outbox WHERE status='queued'").fetchone()[0]

    for deal in deals.values():
        phone = deal_ledger.digits(deal.get("agent_phone"))
        if phone and not any(row["id"] == deal.get("id") for row in entities[phone]):
            entities[phone].append({**_deal_card(deal), "role": "seller"})
    for (phone, number), messages in threads.items():
        messages.sort(key=lambda row: row["at"])
        result["threads"].append({"phone": phone, "number": number, "last_active": messages[-1]["at"],
                                  "deals": entities[phone], "messages": messages})
    result["threads"].sort(key=lambda row: row["last_active"], reverse=True)
    return result


def _deal_card(row):
    return {key: row.get(key) for key in ("id", "street", "city", "state", "ask", "stage", "priority", "ev")}


def snapshot(gateway):
    from engine.auto_negotiator import _na
    na = _na()
    now = gateway.clock().astimezone(timezone.utc)
    deals = _deals()
    st = na.load_state()
    accounts = na.load_accounts()
    reads = na.mailbox_read_health(st, now, accounts)
    mailboxes = [{
        "id": a.id, "address": a.user, "sent_24h": na.sent_in_last(st, now, account=a.id),
        "cap": na.account_cap(a, st, now), "hard_bounces_7d": na.hard_bounces_in(st, now, 24 * 7, a.id),
        "paused": (na.pause_active(st, now, a.id) or {}).get("why"), "read": reads[a.id],
    } for a in accounts]
    for mailbox in mailboxes:
        mailbox["utilization"] = round(mailbox["sent_24h"] / mailbox["cap"], 3) if mailbox["cap"] else None
    active = sorted((d for d in deals.values() if deal_ledger.property_record(d)
                     and d.get("stage") not in {"DEAD", "ASSIGNED_CLOSED"}),
                    key=lambda d: (d.get("priority", 9), -float(d.get("ev") or 0)))
    raw = desk_state.read(priority_directives.registry_path(), {"buyers": []})
    buyers = raw if isinstance(raw, list) else raw.get("buyers", [])
    engaged = {who for deal in active for who, buyer in deal.get("buyers", {}).items()
               if not buyer.get("withdrawn") and (buyer.get("interested") or buyer.get("anti_circumvention_confirmed"))}
    def buyer_card(row):
        return {"name": row.get("name") or row.get("full_name") or row.get("contact_name") or row.get("company")
                or row.get("Contact_or_Company") or " ".join(filter(None, (row.get("first_name"), row.get("last_name"))))
                or row.get("email") or row.get("phone"), "market": row.get("market"), "box": row.get("box"),
                "email": row.get("email") or row.get("verified_email"), "phone": row.get("phone") or row.get("mobile")}

    hot = sorted((buyer_card(b) | {"buy_box_received_at": b.get("buy_box_received_at")} for b in buyers
                  if isinstance(b, dict) and not b.get("do_not_contact")), key=lambda b: (
        not bool({b.get("phone"), b.get("email")} & engaged),
        not bool(b.get("buy_box_received_at")),
        str(b.get("name") or "").casefold(),
    ))
    actions = [{"street": d["street"], **row} for d in active
               for row in (d.get("human_actions") or {}).values() if not row.get("resolved_at")]
    letters = [{"street": d.get("street"), **row} for d in deals.values()
               for row in (d.get("offer_letters_sent") or {}).values()]
    blasts = []
    for deal in active:
        pitches = [a for a in (deal.get("actions") or {}).values() if a.get("kind") == "metro_pitch"]
        if not pitches and not deal.get("metro_blast_at"):
            continue
        blasts.append({"street": deal["street"], "market": deal.get("city") or deal.get("market"),
                       "sent": sum(a.get("status") == "sent" for a in pitches),
                       "pending": sum(a.get("status") == "pending" for a in pitches),
                       "confirmed": sum(bool(deal.get("buyers", {}).get(a["to"], {}).get("confirmation_message_id"))
                                        for a in pitches)})
    return {"as_of": now.isoformat(), "sms": _sms(gateway, deals, now),
            "mailboxes": mailboxes, "active_deals": [_deal_card(d) for d in active[:20]],
            "hot_buyers": [{k: b.get(k) for k in ("name", "market", "box", "email", "phone")} for b in hot[:20]],
            "human_actions": sorted(actions, key=lambda row: row["at"], reverse=True)[:30],
            "offer_letters_sent": sorted(letters, key=lambda row: str(row.get("sent_at")), reverse=True)[:30],
            "metro_blasts": blasts[:30]}


def _e(value):
    return escape(str(value if value is not None else ""))


def _table(headers, rows):
    headings = "".join(f"<th scope='col'>{_e(label)}</th>" for label in headers)
    body = "".join("<tr>" + "".join(f"<td>{_e(value)}</td>" for value in row) + "</tr>" for row in rows)
    return f"<div class='scroll'><table><thead><tr>{headings}</tr></thead><tbody>{body}</tbody></table></div>"


def _when(value):
    return datetime.fromisoformat(value).astimezone(sms_transport.ET).strftime("%b %d at %I:%M %p ET")


def _thread(thread):
    label = " · ".join(f"{d['street']} ({d['role']}, {d['stage']}, ask {d['ask'] or '—'})" for d in thread["deals"])
    messages = "".join(
        f"<li class='{m['direction']}'><small>{'Received' if m['direction'] == 'in' else 'Sent'} "
        f"· {_e(_when(m['at']))} · {_e(m['status'])}</small><p>{_e(m['text'])}</p></li>" for m in thread["messages"]
    )
    return (f"<details><summary><strong>{_e(thread['phone'])}</strong> <span>{_e(label)}</span> "
            f"<small>{_e(_when(thread['last_active']))}</small></summary><p class='line'>Desk line {_e(thread['number'])}</p>"
            f"<ol>{messages}</ol></details>")


def render(data):
    sms = data["sms"]
    metrics = [("Queued", sms["queued"]),
               ("Segments today", sum(sms["segments_today"].values())),
               ("Delivery", ", ".join(f"{k} {v}" for k, v in sorted(sms["delivery"].items())) or "—"),
               ("Carrier brake", ", ".join(f"{sender} · {info['strikes']} strikes"
                                          + (" · throttled" if info["throttled"] else "")
                                          for sender, info in sms["carrier_brake"].items()) or "—")]
    stats = "".join(f"<div><dt>{_e(label)}</dt><dd>{_e(value)}</dd></div>" for label, value in metrics)
    mail = _table(("Mailbox", "Sent / cap (24h)", "Utilization", "Hard bounces (7d)", "Read status"),
                  ((f"{m['id']} · {m['address']}", f"{m['sent_24h']} / {m['cap']}",
                    f"{m['utilization']:.0%}" if m["utilization"] is not None else "—", m["hard_bounces_7d"],
                    m["paused"] or m["read"]["why"] or "Healthy") for m in data["mailboxes"]))
    deals = _table(("Property", "Market", "Ask", "Stage"), ((d["street"], d["city"] or d["state"], d["ask"], d["stage"])
                                                          for d in data["active_deals"]))
    buyers = _table(("Buyer", "Email", "Phone", "Market", "Buy box"),
                    ((b["name"], b["email"], b["phone"], b["market"], b["box"]) for b in data["hot_buyers"]))
    human = _table(("Deal", "Action", "Contact", "When"),
                   ((r["street"], r["kind"], r["contact"], _when(r["at"])) for r in data["human_actions"]))
    offers = _table(("Deal", "Recipient", "Cash offer", "Sent"),
                    ((r["street"], r["recipient"], f"${r['price']:,.0f}", _when(r["sent_at"]))
                     for r in data["offer_letters_sent"]))
    blasts = _table(("Deal", "Metro", "Sent", "Queued", "Confirmed"),
                    ((r["street"], r["market"], r["sent"], r["pending"], r["confirmed"]) for r in data["metro_blasts"]))
    inbox = "".join(_thread(thread) for thread in sms["threads"]) or "<p>No Telnyx conversations yet.</p>"
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Acquisitions desk</title>
<style>
:root{{color-scheme:dark;background:#11191d;color:#eeefe9;font:15px/1.45 system-ui,sans-serif}}
body{{margin:0}} main{{max-width:1160px;margin:auto;padding:clamp(16px,4vw,52px)}} h1{{font-size:clamp(30px,5vw,52px);margin:0}}
h2{{margin:0 0 14px}} small,dt,.line{{color:#abbab9}} section{{margin-top:28px;background:#19262b;border:1px solid #2e4146;border-radius:12px;padding:clamp(12px,3vw,24px)}}
dl{{display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:10px;margin:18px 0 0}} dl div{{padding:12px;border-radius:8px;background:#22363a}}
dd{{margin:3px 0 0;color:#b7f1ca}} .scroll{{overflow:auto}} table{{width:100%;border-collapse:collapse}} th,td{{text-align:left;padding:10px;border-bottom:1px solid #34474c}}
details{{border-top:1px solid #34474c;padding:12px 0}} summary{{cursor:pointer}} summary span{{margin:0 8px}} summary small{{white-space:nowrap}}
ol{{list-style:none;padding:0;display:grid;gap:8px}} li{{padding:9px 12px;max-width:75%;border-radius:8px;background:#24343a;overflow-wrap:anywhere}}
li.out{{justify-self:end;background:#254538}} li p{{white-space:pre-wrap;margin:4px 0 0}} .grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,360px),1fr));gap:16px}}
</style></head><body><main><header><h1>Acquisitions desk</h1><small>Updated {_e(_when(data["as_of"]))}</small>
<dl>{stats}</dl></header><section><h2>Telnyx conversations</h2>{inbox}</section>
<section><h2>Needs Human Action</h2>{human}</section>
<section><h2>Written Offer Letters Sent</h2>{offers}</section>
<section><h2>Active Metro Buyer Blasts</h2>{blasts}</section>
<section><h2>11-Mailbox Daily Utilization</h2>{mail}</section>
<div class="grid"><section><h2>Active deals</h2>{deals}</section><section><h2>Hot buyers</h2>{buyers}</section></div>
</main></body></html>"""


class _DeskAccessLog(logging.Filter):
    def filter(self, record):
        # Uvicorn's access log includes the query string in its second request field.
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and str(args[2]).partition("?")[0] in {"/desk", "/desk/api/status"}:
            record.args = (*args[:2], str(args[2]).partition("?")[0], *args[3:])
        return True


def install(app, gateway):
    logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _DeskAccessLog) for f in logger.filters):
        logger.addFilter(_DeskAccessLog())

    @app.get("/desk", include_in_schema=False)
    def dashboard(request: Request):
        if not _allowed(request):
            return Response(status_code=404, headers=HEADERS)
        return HTMLResponse(render(snapshot(gateway)), headers=HEADERS)

    @app.get("/desk/api/status", include_in_schema=False)
    def status(request: Request):
        if not _allowed(request):
            return Response(status_code=404, headers=HEADERS)
        return JSONResponse(snapshot(gateway), headers=HEADERS)
