"""One-click first-touch text launchpad (operator 2026-11-18): `python scripts/sms_launchpad.py [--out output/sms_launchpad.html]`.

Writes a local HTML page with, per contact who has a phone number and hasn't passed on the deal, a Copy Text button and an
Open Google Voice link. The desk never starts a text itself (TCPA: no automated first text to a cell phone); you send it.

Each row shows the deal (town and county, never the street before the agreement), the buyer fee tier ($10K / $20K / $25K,
that buyer's own quote), the verified MLS number and the text. The text states the all-in price a BUYER pays, never the
seller contract price or our fee. Contacts are screened with `contact_guard.can_contact` (passes, dead numbers, stop lists)
and the buyer-stage preference ("signed contract only" buyers are left out until the contract is executed); a row outside
8:30 AM - 6:30 PM Eastern says when it can go. The page holds phone numbers: `output/` is git-ignored.

The page reads the database this machine has (`wholesaling.db`); after the cloud hand-off that copy is stale, so restore the
latest snapshot first (`manage.py db-sync --unpack`).
"""
from __future__ import annotations

import argparse
import html
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402


@dataclass
class Row:
    name: str
    org: str
    phone10: str
    deal: str
    mls: str
    tier: str
    text: str
    link: str
    note: str = ""


def _first(name: str | None) -> str:
    from engine import human_copy as hc
    return hc.first_name(name, "there")


def build_text(first: str, product: str, town: str, county: str, basis: float, rehab: float, arv: float,
               op_first: str) -> str:
    """<= 480 characters, plain text, no street, no seller price, no fee."""
    rnd = lambda x, step: int(round(float(x) / step) * step)      # noqa: E731
    return (f"Hi {first}, it's {op_first}. As-is {product} in {town}, {county} County: all-in cash price about "
            f"${rnd(basis, 1000):,}, est. rehab ~${rnd(rehab, 5000):,}, ARV ~${rnd(arv, 5000):,}. Want the address and the "
            "full numbers? Reply STOP to opt out.")


def build_rows(session: Session, now: datetime | None = None, limit: int = 60) -> list[Row]:
    from db.models import FirmTarget, Lead
    from engine import contact_guard as cg
    from engine import deal_locks as dl
    from engine import firm_outbox as fo
    from engine import human_copy as hc
    from engine import partner_blast as pb
    op_first = hc.operator().get("first") or "Maharsh"
    rows: list[Row] = []
    leads = [ld for ld in session.scalars(select(Lead).where(Lead.offer_amount.is_not(None)))
             if ld.property is not None and str(getattr(ld.status_stage, "value", ld.status_stage)) not in
             ("DEAD", "DO_NOT_CONTACT", "CLOSED") and not dl.tabled(session, ld.id) and not dl.status_check(session, ld.id)]
    targets = [t for t in session.scalars(select(FirmTarget).where(FirmTarget.phone.is_not(None),
                                                                    FirmTarget.stage.in_(("NEW", "CONTACTED", "REPLIED"))))
               if (t.data_json or {}).get("partner_ok") or t.kind in pb.BUYER_KINDS + pb.AGENT_KINDS]
    for lead in leads:
        e = pb.deal_economics(lead)
        if not e:
            continue
        p = lead.property
        signed = str(getattr(lead.status_stage, "value", lead.status_stage)) in cg.SIGNED_STAGES
        town = (p.city or p.municipality or "").title()
        county = pb._county(p.county)
        product = pb.PRODUCT.get(int(p.dwellings or 1), "multi-family")
        mls = str((p.raw_json or {}).get("mls_number") or "") or "not on record"
        for t in targets:
            if (t.data_json or {}).get("buyer_stage_pref") == "signed_contract_only" and not signed:
                continue
            if t.kind == pb.BUILDER_KIND and not (pb.builder_deal(lead) and (t.data_json or {}).get("partner_ok")):
                continue
            if pb._county(t.county) != county and fo.corridor(t.county) != fo.corridor(county):
                continue
            if not cg.can_contact(session, t, lead, "sms", now, is_reply=True, human=True):
                continue
            mine = pb.deal_economics(lead, t.email)             # the fee THIS contact was quoted
            if not mine:
                continue
            phone10 = "".join(ch for ch in (t.phone or "") if ch.isdigit())[-10:]
            held = cg.quiet(now)
            rows.append(Row(
                name=t.name or t.org or phone10, org=t.org or "", phone10=phone10, deal=f"{product} in {town}, {county} County",
                mls=mls, tier=f"${int(mine['fee'] / 1000)}K fee tier (price ${mine['basis']:,.0f})",
                text=build_text(_first(t.name), product, town, county, mine["basis"], mine["rehab"], mine["arv"], op_first),
                link=f"https://voice.google.com/u/0/messages?itemId=t.%2B1{phone10}",
                note=f"send after {held:%a %-I:%M %p} ET" if held else ""))
    rows.sort(key=lambda r: (r.deal, r.name))
    return rows[:limit]


PAGE = """<!doctype html><meta charset="utf-8"><title>SMS launchpad</title>
<style>body{font:15px system-ui;margin:24px;max-width:960px}table{border-collapse:collapse;width:100%}
td,th{border-bottom:1px solid #ddd;padding:8px;text-align:left;vertical-align:top}.txt{font-family:ui-monospace,monospace;
font-size:13px;max-width:420px}button,a.go{padding:6px 10px;margin:2px;border:1px solid #888;border-radius:6px;background:#f4f4f4;
cursor:pointer;text-decoration:none;color:#000;display:inline-block}.n{color:#a60}</style>
<h1>SMS launchpad</h1><p>@COUNT@ contacts. Texts go from your own Google Voice number, by you: copy, open Voice, paste, send.
Nothing here is sent by the desk. Generated @WHEN@.</p>
<table><tr><th>Contact</th><th>Deal</th><th>Fee tier / MLS #</th><th>Text</th><th></th></tr>@ROWS@</table>
<script>function c(i){navigator.clipboard.writeText(document.getElementById('t'+i).innerText)}</script>"""


def render(rows: list[Row], when: datetime) -> str:
    body = []
    for i, r in enumerate(rows):
        body.append(
            f"<tr><td>{html.escape(r.name)}<br><small>{html.escape(r.org)}<br>{html.escape(r.phone10)}</small></td>"
            f"<td>{html.escape(r.deal)}</td><td>{html.escape(r.tier)}<br><small>MLS # {html.escape(r.mls)}</small></td>"
            f"<td class=txt id=t{i}>{html.escape(r.text)}<div class=n>{html.escape(r.note)}</div></td>"
            f"<td><button onclick=\"c({i})\">Copy Text</button><a class=go target=_blank href=\"{html.escape(r.link)}\">"
            "Open Google Voice</a></td></tr>")
    return PAGE.replace("@COUNT@", str(len(rows))).replace("@WHEN@", f"{when:%Y-%m-%d %H:%M}").replace("@ROWS@", "".join(body))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", default=str(ROOT / "output" / "sms_launchpad.html"))
    ap.add_argument("--limit", type=int, default=60)
    args = ap.parse_args(argv)
    from db.database import session_scope
    now = datetime.now()
    with session_scope() as s:
        rows = build_rows(s, now, args.limit)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(rows, now), encoding="utf-8")
    print(f"{len(rows)} contacts -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
