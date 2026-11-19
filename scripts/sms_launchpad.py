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
from datetime import date, datetime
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
    section: str = "buyers"            # buyers (Section 1) | agents (Section 2)


def _first(name: str | None) -> str:
    from engine import human_copy as hc
    return hc.first_name(name, "there")


def _digits(v: str | None) -> str:
    return "".join(ch for ch in (v or "") if ch.isdigit())[-10:]


def build_text(first: str, product: str, town: str, county: str, basis: float, rehab: float, arv: float,
               op_first: str, walkthrough: str = "", tentative: str = "") -> str:
    """<= 480 characters, plain text, no street, no seller price, no fee. `walkthrough` = a CONFIRMED window,
    `tentative` = a window the listing agent has not confirmed yet."""
    from engine import human_copy as hc
    rnd = lambda x, step: int(round(float(x) / step) * step)      # noqa: E731
    # the operator never attends: the buyer (or their contractor) walks it on-site in the confirmed window
    walk = (f" {hc.buyer_walk_line(walkthrough)}" if walkthrough else
            f" {hc.buyer_walk_tentative_line(tentative)}" if tentative else "")
    return (f"Hi {first}, it's {op_first}. As-is {product} in {town}, {county} County: all-in cash price about "
            f"${rnd(basis, 1000):,}, est. rehab ~${rnd(rehab, 5000):,}, ARV ~${rnd(arv, 5000):,}.{walk} Want the address and "
            "the full numbers? Reply STOP to opt out.")


def _when(wt: dict | None) -> datetime | None:
    try:
        return datetime.strptime(str((wt or {}).get("when") or "")[:20].strip(), "%a %Y-%m-%d %H:%M")
    except ValueError:
        return None


def _today(today: date | None = None) -> date:
    from zoneinfo import ZoneInfo
    return today or datetime.now(ZoneInfo("America/New_York")).date()


def _local_date(now: datetime | None) -> date | None:
    from zoneinfo import ZoneInfo
    if now is None:
        return None
    return now.astimezone(ZoneInfo("America/New_York")).date() if now.tzinfo else now.date()


def _words(when: datetime) -> str:
    return f"{when:%A} at {when.hour % 12 or 12}:{when:%M} {'AM' if when.hour < 12 else 'PM'}"


def _walk_words(wt: dict | None, today: date | None = None) -> str:
    """"Thu 2026-11-19 14:00" -> "Thursday at 2:00 PM", only for a CONFIRMED record (a truthy `confirmed`) whose date is
    today or later. Empty for an unconfirmed, unparseable or past record (see `_tentative_words`)."""
    when = _when(wt)
    if when is None or not (wt or {}).get("confirmed") or when.date() < _today(today):
        return ""
    return _words(when)


def _tentative_words(wt: dict | None, today: date | None = None) -> str:
    """The same words for a record the listing agent has not confirmed (empty when confirmed, unparseable or past)."""
    when = _when(wt)
    if when is None or (wt or {}).get("confirmed") or when.date() < _today(today):
        return ""
    return _words(when)


def _checkin(first: str, street: str, walkthrough: str, op_first: str, tentative: str = "") -> str:
    """For a buyer who already has the address and the numbers (agreed not to go around us, pitched this house)."""
    from engine import human_copy as hc
    walk = (f" {hc.buyer_walk_line(walkthrough)}" if walkthrough else
            f" {hc.buyer_walk_tentative_line(tentative)}" if tentative else "")
    return (f"Hi {first}, it's {op_first}. Checking in on {street}.{walk} Have you had a chance to run the numbers? "
            "Reply STOP to opt out.")


def _priority_key(priority: list[str]):
    order = {_digits(p): i for i, p in enumerate(priority or []) if _digits(p)}
    return lambda r: (order.get(r.phone10, len(order)), r.deal, r.name)


def build_rows(session: Session, now: datetime | None = None, limit: int = 60, *, priority: list[str] | None = None,
               agents_window: str = "") -> list[Row]:
    """Section 1: buyers / builders for the deals that have a confirmed walkthrough (every deal with an offer when none
    has one). Section 2: the listing agents of the houses the operator scouted by hand (`upsert_lead`), for an
    availability text with no price. `priority` phone numbers go first, in that order."""
    from db.models import Contact, FirmTarget, Lead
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
    walking = [ld for ld in leads if dl.walkthrough(session, ld.id)]
    leads = walking or leads
    targets = [t for t in session.scalars(select(FirmTarget).where(FirmTarget.phone.is_not(None),
                                                                    FirmTarget.stage.in_(("NEW", "CONTACTED", "REPLIED"))))
               if (t.data_json or {}).get("partner_ok") or t.kind in pb.BUYER_KINDS + pb.AGENT_KINDS]
    held = cg.quiet(now)
    for lead in leads:
        e = pb.deal_economics(lead)
        if not e:
            continue
        p = lead.property
        from core.states import assignable, property_state
        from engine import state_rules
        _st = property_state(p)
        if not state_rules.check_state(_st)[0] or not assignable(_st):
            continue                        # a buyer text carries our fee: never for a blocked state or PA (no fee for an equitable interest)
        if dl.no_assignment(session, lead.id):
            continue                        # the seller will not take an assignment: no buyer is told about it
        signed = str(getattr(lead.status_stage, "value", lead.status_stage)) in cg.SIGNED_STAGES
        town = (p.city or p.municipality or "").title()
        county = pb._county(p.county)
        product = pb.PRODUCT.get(int(p.dwellings or 1), "multi-family")
        mls = str((p.raw_json or {}).get("mls_number") or "") or "not on record"
        wt = dl.walkthrough(session, lead.id)
        today = _today(_local_date(now))
        walk, pencil = _walk_words(wt, today), _tentative_words(wt, today)
        street = hc.street(p.street_address)
        for t in targets:
            d = t.data_json or {}
            if d.get("buyer_stage_pref") == "signed_contract_only" and not signed:
                continue
            if t.kind == pb.BUILDER_KIND and not (pb.builder_deal(lead) and d.get("partner_ok")):
                continue
            if pb._county(t.county) != county and fo.corridor(t.county) != fo.corridor(county):
                continue
            if not cg.can_contact(session, t, lead, "sms", now, is_reply=True, human=True):
                continue
            mine = pb.deal_economics(lead, t.email)             # the fee THIS contact was quoted
            if not mine:
                continue
            known = bool(d.get("nda_signed")) and (str(lead.id) in {str(x) for x in d.get("pitched_leads") or []}
                                                   or any(k.startswith("pitched_") and v and street.lower().startswith(
                                                       k[len("pitched_"):].replace("_", " ")) for k, v in d.items()))
            phone10 = _digits(t.phone)
            first = _first(t.name)
            text = (_checkin(first, street, walk, op_first, pencil) if known else
                    build_text(first, product, town, county, mine["basis"], mine["rehab"], mine["arv"], op_first, walk,
                               pencil))
            rows.append(Row(
                name=t.name or t.org or phone10, org=t.org or "", phone10=phone10, deal=f"{product} in {town}, {county} County",
                mls=mls, tier=f"${int(mine['fee'] / 1000)}K fee tier (price ${mine['basis']:,.0f})", text=text,
                link=f"https://voice.google.com/u/0/messages?itemId=t.%2B1{phone10}",
                note=("check-in: has the address and numbers; " if known else "") + (f"send after {held:%a %-I:%M %p} ET" if held else "")))
    # Section 2: the listing agents of the houses scouted by hand (never a HUD-bid-only house)
    for lead in session.scalars(select(Lead).where(Lead.primary_source == "operator")):
        p = lead.property
        if p is None or (p.raw_json or {}).get("skip_direct_offer"):
            continue
        agent = next((c for c in lead.contacts if c.contact_type == "LISTING_AGENT" and c.phone), None)
        if agent is None or not cg.can_contact(session, agent, lead, "sms", now, is_reply=True, human=True):
            continue
        street = hc.street(p.street_address)
        town = (p.city or p.municipality or "").title()
        phone10 = _digits(agent.phone)
        text = (f"Hi {_first(agent.name)}, it's {op_first}. Is {street} in {town} still available, or already in attorney "
                "review? I'm an investor buying as a principal, no buyer's agent. Reply STOP to opt out.")
        rows.append(Row(name=agent.name or phone10, org=agent.company or "", phone10=phone10, deal=f"{street}, {town}",
                        mls=str((p.raw_json or {}).get("mls_number") or "") or "not on record",
                        tier="Touch 1: availability, no price", text=text,
                        link=f"https://voice.google.com/u/0/messages?itemId=t.%2B1{phone10}",
                        note=(f"text {agents_window} ET; " if agents_window else "") + (f"not before {held:%a %-I:%M %p}" if held else ""),
                        section="agents"))
    key = _priority_key(priority or [])
    buyers = sorted((r for r in rows if r.section == "buyers"), key=key)[:limit]
    agents = sorted((r for r in rows if r.section == "agents"), key=lambda r: (r.deal, r.name))
    return buyers + agents


PAGE = """<!doctype html><meta charset="utf-8"><title>SMS launchpad</title>
<style>body{font:15px system-ui;margin:24px;max-width:980px}table{border-collapse:collapse;width:100%;margin-bottom:28px}
td,th{border-bottom:1px solid #ddd;padding:8px;text-align:left;vertical-align:top}.txt{font-family:ui-monospace,monospace;
font-size:13px;max-width:420px}button,a.go{padding:6px 10px;margin:2px;border:1px solid #888;border-radius:6px;background:#f4f4f4;
cursor:pointer;text-decoration:none;color:#000;display:inline-block}.n{color:#a60}</style>
<h1>SMS launchpad</h1><p>@COUNT@ contacts. Texts go from your own Google Voice number, by you: copy, open Voice, paste, send.
Nothing here is sent by the desk. Generated @WHEN@.</p>@SECTIONS@
<script>function c(i){navigator.clipboard.writeText(document.getElementById('t'+i).innerText)}</script>"""

TITLES = {"buyers": "Section 1: buyers and builders for the confirmed walkthrough",
          "agents": "Section 2: listing agents to text (availability, no price)"}


def _table(rows: list[Row], start: int) -> str:
    body = []
    for i, r in enumerate(rows, start):
        body.append(
            f"<tr><td>{html.escape(r.name)}<br><small>{html.escape(r.org)}<br>{html.escape(r.phone10)}</small></td>"
            f"<td>{html.escape(r.deal)}</td><td>{html.escape(r.tier)}<br><small>MLS # {html.escape(r.mls)}</small></td>"
            f"<td class=txt id=t{i}>{html.escape(r.text)}<div class=n>{html.escape(r.note)}</div></td>"
            f"<td><button onclick=\"c({i})\">Copy Text</button><a class=go target=_blank href=\"{html.escape(r.link)}\">"
            "Open Google Voice</a></td></tr>")
    return ("<table><tr><th>Contact</th><th>Deal</th><th>Fee tier / MLS #</th><th>Text</th><th></th></tr>"
            + "".join(body) + "</table>")


def render(rows: list[Row], when: datetime, agents_window: str = "") -> str:
    parts, n = [], 0
    for section in ("buyers", "agents"):
        chunk = [r for r in rows if r.section == section]
        if chunk:
            title = TITLES[section] + (f" ({agents_window} ET)" if section == "agents" and agents_window else "")
            parts.append(f"<h2>{html.escape(title)}</h2>" + _table(chunk, n))
            n += len(chunk)
    return PAGE.replace("@COUNT@", str(len(rows))).replace("@WHEN@", f"{when:%Y-%m-%d %H:%M}").replace("@SECTIONS@", "".join(parts))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", default=str(ROOT / "output" / "sms_launchpad.html"))
    ap.add_argument("--limit", type=int, default=60)
    ap.add_argument("--priority", default="", help="comma-separated phone numbers to list first, in order")
    ap.add_argument("--agents-window", default="", help='e.g. "9:15-10:00 AM": when to text the listing agents')
    args = ap.parse_args(argv)
    from db.database import session_scope
    now = datetime.now()
    with session_scope() as s:
        rows = build_rows(s, now, args.limit, priority=args.priority.split(",") if args.priority else None,
                          agents_window=args.agents_window)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(rows, now, args.agents_window), encoding="utf-8")
    print(f"{len(rows)} contacts -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
