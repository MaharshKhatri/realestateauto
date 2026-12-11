"""The private, read-only mobile page at /desk (operator 2026-12-04): what the machine is doing, without opening Gmail or the Mac.

Served by the same loopback service as the SMS webhook (127.0.0.1:8107 behind the Cloudflare tunnel). A request needs the token in
`DESK_TOKEN` (/etc/autonomous-acquisitions.env, never in git) as ?token=... or `Authorization: Bearer`; anything else is 401. It only
reads files; nothing on this page can send, change or release anything. Phone numbers show only their last four digits and e-mail
addresses are left out."""
from __future__ import annotations

import hmac
import html
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

ROOT = Path(__file__).resolve().parents[1]
ET = ZoneInfo("America/New_York")
HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex, nofollow",
           "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"}
CSS = """body{font:15px/1.45 -apple-system,system-ui,sans-serif;margin:0;padding:12px;background:#f6f7f9;color:#14171a}
h1{font-size:19px;margin:4px 0 10px}h2{font-size:15px;margin:18px 0 6px;text-transform:uppercase;letter-spacing:.04em;color:#556}
.card{background:#fff;border-radius:10px;padding:10px 12px;box-shadow:0 1px 3px #0001;overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:13px}td,th{padding:4px 6px;border-bottom:1px solid #eee;text-align:left;vertical-align:top}
.pill{display:inline-block;padding:3px 10px;border-radius:99px;background:#14171a;color:#fff;font-weight:600;font-size:13px}
.big{font-size:24px;font-weight:700}.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}.muted{color:#778;font-size:12px}"""


def authorized(request: Request) -> bool:
    expected = os.environ.get("DESK_TOKEN", "").strip()
    if len(expected) < 24:
        return False
    got = request.query_params.get("token") or ""
    auth = request.headers.get("authorization") or ""
    if not got and auth.lower().startswith("bearer "):
        got = auth[7:].strip()
    return bool(got) and hmac.compare_digest(got.encode(), expected.encode())


def _json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _when(stamp: Any) -> str:
    try:
        t = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return str(stamp or "")[:16]
    if t.tzinfo is None:
        t = t.replace(tzinfo=ET)
    return t.astimezone(ET).strftime("%a %-I:%M %p")


def _last4(phone: Any) -> str:
    digits = "".join(c for c in str(phone or "") if c.isdigit())
    return f"…{digits[-4:]}" if digits else "?"


def _table(head: list[str], rows: list[list[Any]], empty: str = "nothing yet") -> str:
    if not rows:
        return f"<div class='card muted'>{html.escape(empty)}</div>"
    h = "".join(f"<th>{html.escape(x)}</th>" for x in head)
    body = "".join("<tr>" + "".join(f"<td>{html.escape(str(c if c is not None else ''))}</td>" for c in row) + "</tr>" for row in rows)
    return f"<div class='card'><table><tr>{h}</tr>{body}</table></div>"


def _ai_spend(now) -> dict | None:
    """v6.4: the read-only AI spend block (counts and dollars only)."""
    try:
        from engine import ai_spend
        return ai_spend.summary(now if getattr(now, "tzinfo", None) else None)
    except Exception:                                                # noqa: BLE001 - the desk page never fails on the ledger
        return None


def _convo_quality(now) -> str:
    try:
        from engine import conversation                                  # v6.6 Part G: the [CONVO-QUALITY] line (counts only)
        return conversation.quality_line(now if getattr(now, "tzinfo", None) else None)
    except Exception:                                                     # noqa: BLE001
        return ""


def _stuck_line(now) -> str:
    try:
        from engine import redraft                                       # v6.8: replies nobody answered automatically (24 h, counts only)
        return redraft.stuck_line(now if getattr(now, "tzinfo", None) else None)
    except Exception:                                                     # noqa: BLE001
        return ""


def _unanswered_count() -> int | None:
    try:
        from engine import unanswered
        return unanswered.last_count().get("count")
    except Exception:                                                  # noqa: BLE001
        return None


def snapshot(now: datetime | None = None) -> dict[str, Any]:
    """Every number on the page, read from the files the sender, the reply engine, the orchestrator and the SMS gateway write."""
    sys.path.insert(0, str(ROOT / "scripts"))
    import national_autopilot as na

    now = (now or datetime.now(ET)).astimezone(ET)
    drops = na.DROPS
    state_dir = Path(os.environ.get("SMS_STATE_DIR") or ROOT / "state")
    st = na.load_state()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    sends = [r for r in st.get("sends") or [] if str(r.get("status")) != "sending"]
    boxes = []
    for a in na.load_accounts():
        mine = [r for r in sends if na.rec_account(r) == a.id and (na.parse_iso(r.get("timestamp")) or midnight) >= midnight]
        paused = na.pause_active(st, now, a.id)
        boxes.append({"mailbox": a.user.split("@")[0] + " @" + a.user.split("@")[-1].split(".")[0], "today": len(mine),
                      "last24": na.sent_in_last(st, now, account=a.id), "cap": na.account_cap(a, st, now),
                      "state": ("paused: " + str(paused.get("why"))[:40]) if paused else "ok"})
    approvals = _json(drops / "pending_reply_approvals.json", {})
    items = approvals.get("items", []) if isinstance(approvals, dict) else approvals or []
    orch = _json(ROOT / "state" / "orchestrator_status.json", {})
    sms = {"campaign": _json(state_dir / "telnyx_campaign.json", {}), "inbound": [], "outbound": {}, "queued": 0}
    db = state_dir / "sms_compliance.db"
    if db.exists():
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
            sms["inbound"] = con.execute("SELECT received_at, from_phone, substr(text,1,140) FROM inbound ORDER BY received_at DESC LIMIT 8").fetchall()
            sms["outbound"] = dict(con.execute("SELECT status, count(*) FROM outbound GROUP BY status").fetchall())
            sms["queued"] = con.execute("SELECT count(*) FROM outbox WHERE status='queued'").fetchone()[0]
            con.close()
        except sqlite3.Error:
            pass
    convos = _json(state_dir / "ceo_conversations.json", {})
    pending = sorted((i for i in items if i.get("status") == "pending"), key=lambda i: -float(i.get("weight") or 0))
    queue = na.load_queue()
    partners = na.load_partner_queue()
    return {"now": now, "mode": orch.get("mode") or "?", "shift": orch.get("shift") or "?", "orch": orch, "boxes": boxes,
            "recent_sent": [{"ts": r.get("timestamp"), "box": na.rec_account(r), "street": r.get("street"), "state": r.get("state"),
                             "track": r.get("kind") or r.get("track"), "status": r.get("status")} for r in sends[-20:]][::-1],
            "received": sorted(items, key=lambda i: str(i.get("created") or ""), reverse=True)[:12],
            "pending": pending[:8], "pending_count": len(pending),
            "active": [c for c in (convos.values() if isinstance(convos, dict) else []) if c.get("status") == "active"][:10],
            "sms": sms, "queue": len(queue), "partners": len(partners), "held": sum(1 for i in queue if i.get("held")),
            "buyers": len((_json(state_dir / "verified_buyers.json", {}) or {}).get("buyers", [])),
            "money": _money_rows(now), "unanswered": _unanswered_count(), "pool": _pool_lines(now),
            "ai_spend": _ai_spend(now), "convo_quality": _convo_quality(now), "stuck_rate": _stuck_line(now)}


def _pool_lines(now: datetime) -> list[str]:
    """v6.5: the text number pool, last four digits only (engine/sms_transport.pool_lines)."""
    try:
        from engine import sms_transport
        return sms_transport.pool_lines(now)
    except Exception:                                           # noqa: BLE001 - the page never fails on this section
        return ["TEXT NUMBERS: unreadable right now"]


def _money_rows(now: datetime) -> list[dict[str, Any]]:
    """v5.6: the same ranked call list as the 8:15 AM [MONEY-SHEET] e-mail; phones to the last four digits only."""
    try:
        from engine import money_sheet
        return money_sheet.rows(now)[:15]
    except Exception:                                           # noqa: BLE001 - the page never fails on this section
        return []


def render(s: dict[str, Any]) -> str:
    orch, sms = s["orch"], s["sms"]
    campaign = sms["campaign"] or {}
    sent_today = sum(b["today"] for b in s["boxes"])
    cap = sum(b["cap"] for b in s["boxes"])
    credits = orch.get("credits") or {}
    last_refill = orch.get("last_refill") or {}
    out = ["<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>",
           "<meta http-equiv='refresh' content='60'><meta name='robots' content='noindex'><title>Desk</title>",
           f"<style>{CSS}</style></head><body>",
           f"<h1>Desk <span class='pill'>{html.escape(str(s['mode']))}</span></h1>",
           f"<div class='muted'>{s['now']:%a %b %-d, %-I:%M %p} ET · shift {html.escape(str(s['shift']))} · orchestrator {_when(orch.get('updated_at'))} · refreshes every minute</div>",
           "<div class='grid' style='margin-top:10px'>",
           f"<div class='card'><div class='big'>{sent_today}</div><div class='muted'>sent today / {cap} cap</div></div>",
           f"<div class='card'><div class='big'>{html.escape(str(orch.get('eligible_live', orch.get('eligible', '?'))))}</div><div class='muted'>eligible now (target {html.escape(str(orch.get('target', '?')))})</div></div>",
           f"<div class='card'><div class='big' style='{'color:#c0392b' if (orch.get('supply') or {}).get('low') else ''}'>{html.escape(str((orch.get('supply') or {}).get('days', '?')))}</div><div class='muted'>days of fresh leads (target 3; red under 1)</div></div>",
           f"<div class='card'><div class='big'>{s['pending_count']}</div><div class='muted'>replies waiting on you</div></div>"
           f"<div class='card'><div class='big'>{s.get('unanswered') if s.get('unanswered') is not None else '?'}</div><div class='muted'>unanswered 45+ min</div></div>"
           + (f"<div class='card'><div class='big'>${float(s['ai_spend']['today_usd']):.2f}</div><div class='muted'>AI today / ${float(s['ai_spend']['daily_cap_usd']):.2f} cap; "
              f"cycle ${float(s['ai_spend']['cycle_spent_usd'] or 0):.2f} of ${float(s['ai_spend']['cycle_cap_usd'] or 0):.2f}</div></div>" if s.get("ai_spend") else "")
           + "</div>",
           (f"<div class='muted' style='margin-top:6px'>{html.escape(s['convo_quality'])}</div>" if s.get("convo_quality") else ""),
           (f"<div class='muted' style='margin-top:6px'>{html.escape(s['stuck_rate'])}</div>" if s.get("stuck_rate") else ""),
           "<h2>Replies waiting</h2>",
           _table(["#", "type", "house", "mailbox", "when"], [[i.get("id"), i.get("scenario"), f"{i.get('street') or ''} {i.get('state') or ''}", i.get("mailbox"), _when(i.get("created"))] for i in s["pending"]], "no reply is waiting"),
           "<h2>Money call sheet</h2>",
           _table(["house", "stage", "spread x odds", "agent", "phone", "say"],
                  [[r["house"], r["stage"], f"${r['score']:,.0f}" if r["score"] else ("over ceiling" if r["floor"] else "net unknown"), r["name"],
                    _last4(r["phone"]), r["script"]] for r in s.get("money") or []], "no warm threads"),
           "<h2>Top active deals</h2>",
           _table(["house", "state", "status", "next"], [[c.get("street"), c.get("state"), c.get("signal") or c.get("status"), c.get("deadline") or ""] for c in s["active"]], "no active conversations"),
           "<h2>Mailboxes</h2>",
           _table(["mailbox", "today", "24 h", "cap", "state"], [[b["mailbox"], b["today"], b["last24"], b["cap"], b["state"]] for b in s["boxes"]]),
           "<h2>Recently sent</h2>",
           _table(["when", "box", "house / buyer", "kind", "status"], [[_when(r["ts"]), r["box"], f"{r['street'] or ''} {r['state'] or ''}", r["track"], r["status"]] for r in s["recent_sent"]]),
           "<h2>Recently received</h2>",
           _table(["when", "type", "house", "status"], [[_when(i.get("created")), i.get("scenario"), f"{i.get('street') or ''} {i.get('state') or ''}", i.get("status")] for i in s["received"]]),
           "<h2>Texts</h2>",
           f"<div class='card'>10DLC: <b>{html.escape(str(campaign.get('status') or 'unknown'))}</b> · texting {'ON' if campaign.get('provisioned') else 'queued'} · "
           f"sent {html.escape(str((sms['outbound'] or {}).get('sent', 0)))} · queued {sms['queued']}</div>",
           _table(["when", "from", "text"], [[_when(r[0]), _last4(r[1]), r[2]] for r in sms["inbound"]], "no texts received"),
           "<pre class='muted'>" + html.escape("\n".join(s.get("pool") or [])) + "</pre>",
           "<h2>Queue and verifiers</h2>",
           _table(["item", "count"], [["listings queued (held)", f"{s['queue']} ({s['held']})"], ["buyer notes queued", s["partners"]],
                                      ["verified buyers on file", s["buyers"]], ["last refill appended", last_refill.get("appended", "-")],
                                      ["last refill", _when(orch.get("last_refill_at")) if orch.get("last_refill_at") else "-"],
                                      ["next send day's ceiling", orch.get("next_ceiling", "?")],
                                      *[[f"verifier credits: {k}", int(v) if isinstance(v, float) else v] for k, v in credits.items() if v is not None]]),
           "</body></html>"]
    return "".join(out)


def install_desk(app: FastAPI) -> None:
    @app.get("/desk", include_in_schema=False)
    def desk(request: Request):
        if not authorized(request):
            return PlainTextResponse("unauthorized", status_code=401, headers=HEADERS)
        try:
            page = render(snapshot())
        except Exception as exc:                                # noqa: BLE001 - never an error page that echoes data
            return PlainTextResponse(f"desk error: {type(exc).__name__}", status_code=500, headers=HEADERS)
        return HTMLResponse(page, headers=HEADERS)
