"""The daily sheriff-sale equity digest: an INTERNAL e-mail "[njw-sheriff] <date>" to the operator's own inbox.

Source: the active CivilView SHERIFF_SALE signals (agents/scrapers/sheriff_sale_agent.py), tiered by equalized-value
equity (tier A >= $150K, B >= $75K) with the partial-payoff and condo / townhouse unit guards, split into the two FRFPA
queues (presumed_exempt / frfpa_letters_only) and sorted urgent first (sale within 7 days or <= 1 adjournment left,
then tier A before B, then the sale date).

What it never shows: a defendant, an owner or any person's name (the plaintiff only when it is an entity, else
"(individual)"), nor an address on a Daniel's Law / stop suppression (that row reads "lead #<id>" with the county only).
It is research for the operator: no e-mail, call or letter goes anywhere because of it, and the public run log gets
counts only (sheriff_tier_a / sheriff_tier_b / sheriff_digest_mailed). Soliciting a homeowner in foreclosure is
regulated by the Foreclosure Rescue Fraud Prevention Act (N.J.S.A. 46:10B-53 to -68), so owners are reached only by
letters the operator approves (engine/direct_mail.py), never with a promise to stop or postpone a sale.

`daily_tick` is the one hook engine/swarm_firm.tick calls: once a day it builds the digest and mails it through
swarm_firm.mail_internal (the same path as s10's "[njw-s10]" queue).
"""
from __future__ import annotations

import logging
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from agents.scrapers.sheriff_sale_agent import (CLOSED_STATUS, SOURCE, assess_sale, sale_sort_key, URGENT_ADJOURNMENTS_LEFT,
                                                URGENT_DAYS)
from core.text import clean, muni_base, postal_title
from db.models import DistressSignal, SignalType, SwarmState

log = logging.getLogger(__name__)

STATE_KEY = "sheriff_digest"
HORIZON_DAYS = 180
LISTED = (SignalType.STALE_LISTING, SignalType.ACTIVE_LISTING)
HEAD = ["#", "Property", "County", "Sale date", "Adj. left", "Payoff", "Equity est.*", "Tier", "Queue", "Plaintiff"]
WIDTHS = [0.3, 2.0, 0.8, 1.0, 0.6, 0.85, 0.95, 0.4, 1.8, 1.4]
QUEUE_GUIDANCE = {
    "presumed_exempt": "confirm occupancy before any offer below 82% of fair market value; the listing agent when it is "
                       "listed; letters otherwise",
    "frfpa_letters_only": "letters only: HUD / LSNJ help lines, 82% of fair market value, never a promise to stop or "
                          "postpone the sale",
}


@dataclass
class DigestRow:
    lead_id: int | None
    property_id: int
    street: str                      # "lead #<id>" when the address is on a suppression list
    town: str
    county: str
    sale_date: date | None
    days_to_sale: int | None
    adjournments_used: int
    adjournments_left: int
    payoff: float | None
    equity_estimate: float | None
    tier: str
    queue: str
    plaintiff: str                   # an entity's name, else "(individual)"
    listed: bool
    suppressed: bool
    urgent: bool

    def place(self) -> str:
        return self.street if self.suppressed else f"{self.street}, {self.town}".strip(", ")

    def queue_label(self) -> str:
        return f"{self.queue} (listed: agent route)" if self.listed and self.queue == "presumed_exempt" else self.queue

    def cells(self, i: int) -> list[str]:
        sale = f"{self.sale_date:%b %-d, %Y}" if self.sale_date else "-"
        if self.urgent:
            sale = f"<b>{sale}</b> URGENT"
        money = lambda v: f"${v:,.0f}" if v else "-"          # noqa: E731
        return [str(i), self.place(), self.county, sale, str(self.adjournments_left), money(self.payoff),
                money(self.equity_estimate), self.tier, self.queue_label(), self.plaintiff]

    def line(self, i: int) -> str:
        sale = f"{self.sale_date:%Y-%m-%d}" if self.sale_date else "no date"
        flag = " URGENT" if self.urgent else ""
        pay = f"${self.payoff:,.0f}" if self.payoff else "-"
        eq = f"${self.equity_estimate:,.0f}" if self.equity_estimate else "-"
        return (f"{i}. [{self.tier}] {self.place()} ({self.county}) sale {sale}{flag}; adjournments left "
                f"{self.adjournments_left}; payoff {pay}; equity est. {eq}; {self.queue_label()}; plaintiff {self.plaintiff}")


@dataclass
class Digest:
    day: date
    rows: list[DigestRow] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def text(self) -> str:
        c = self.counts
        head = (f"[njw-sheriff] {self.day:%Y-%m-%d}: {c.get('tier_a', 0)} tier A, {c.get('tier_b', 0)} tier B "
                f"({c.get('presumed_exempt', 0)} presumed exempt, {c.get('frfpa_letters_only', 0)} FRFPA letters only; "
                f"{c.get('urgent', 0)} urgent).")
        lines = [head, "", "Internal research for the operator only. No names; suppressed addresses show as lead #<id>."]
        lines += [r.line(i) for i, r in enumerate(self.rows, 1)]
        if not self.rows:
            lines.append("No tier A or B sheriff sales in the window today.")
        lines += ["", "*Equity estimate = MOD-IV assessment / the town's Chapter 123 average ratio, less the payoff and "
                  "stated prior liens. Public-record screening, not an appraisal.",
                  "Queues: presumed_exempt = " + QUEUE_GUIDANCE["presumed_exempt"] + ". frfpa_letters_only = "
                  + QUEUE_GUIDANCE["frfpa_letters_only"] + "."]
        return "\n".join(lines)


def _town(prop: Any) -> str:
    return postal_title(muni_base(prop.municipality)) or postal_title(prop.city) or ""


def _plaintiff(sig: DistressSignal) -> str:
    from engine.streams.base import entity_like
    name = clean(sig.plaintiff_or_lienholder or "")
    return name if name and entity_like(name) else "(individual)"


def _prop_listed(prop: Any) -> bool:
    return any(s.active and s.signal_type in LISTED for s in prop.signals)


def build_digest(session: Session, now: datetime | date, table: dict[str, Any] | None = None) -> Digest:
    """Every active, open sheriff sale from today to `HORIZON_DAYS` out, re-tiered from the stored figures (so sales
    scraped before the tiering existed are covered too), the tier A / B rows sorted for the operator."""
    from engine.streams.base import address_ok
    today = now.date() if isinstance(now, datetime) else now
    sigs = session.scalars(select(DistressSignal).where(
        DistressSignal.signal_type == SignalType.SHERIFF_SALE, DistressSignal.source == SOURCE,
        DistressSignal.active.is_(True), DistressSignal.scheduled_auction_date >= today)).all()
    counts: dict[str, int] = {"tier_a": 0, "tier_b": 0, "tier_c": 0, "no_tier": 0, "presumed_exempt": 0,
                              "frfpa_letters_only": 0, "urgent": 0, "examined": 0}
    rows: list[DigestRow] = []
    seen_props: set[int] = set()
    for sig in sorted(sigs, key=lambda s: (s.scheduled_auction_date, s.id)):
        meta = dict(sig.raw_metadata_json or {})
        sale = sig.scheduled_auction_date
        if (sale - today).days > HORIZON_DAYS or meta.get("on_hold") or CLOSED_STATUS.search(sig.status or ""):
            continue
        prop = sig.property
        if prop is None or prop.id in seen_props:          # one row per house (its earliest open sale)
            continue
        seen_props.add(prop.id)
        counts["examined"] += 1
        a = assess_sale(
            net_value=prop.assessed_total, mun_code=prop.mun_code,
            payoff=meta.get("payoff_estimate") or sig.amount_owed or meta.get("upset_amount"),
            prior_liens=meta.get("prior_liens"), bldg_desc=prop.building_desc,
            address=meta.get("address") or prop.street_address, occupancy=meta.get("occupancy"),
            absentee=prop.is_absentee, adjournments_used=meta.get("adjournments_total"), table=table)
        tier = a["tier"]
        counts["tier_" + tier.lower() if tier else "no_tier"] += 1
        if tier not in ("A", "B"):
            continue
        counts[a["frfpa_queue"]] += 1
        days = (sale - today).days
        urgent = days <= URGENT_DAYS or a["adjournments_left"] <= URGENT_ADJOURNMENTS_LEFT
        counts["urgent"] += int(urgent)
        lead = prop.lead
        suppressed = not address_ok(session, prop)
        label = f"lead #{lead.id}" if lead is not None else f"property #{prop.id}"
        rows.append(DigestRow(
            lead_id=lead.id if lead is not None else None, property_id=prop.id,
            street=label if suppressed else postal_title(prop.street_address or meta.get("address") or "") or label,
            town="" if suppressed else _town(prop), county=prop.county, sale_date=sale, days_to_sale=days,
            adjournments_used=a["adjournments_used"], adjournments_left=a["adjournments_left"],
            payoff=meta.get("payoff_estimate") or sig.amount_owed, equity_estimate=a["equity_estimate"], tier=tier,
            queue=a["frfpa_queue"], plaintiff=_plaintiff(sig), listed=_prop_listed(prop), suppressed=suppressed,
            urgent=urgent))
    rows.sort(key=lambda r: sale_sort_key(r.sale_date, r.adjournments_left, r.tier, today))
    return Digest(day=today, rows=rows, counts=counts)


def render_pdf(path: Path, digest: Digest, operator: dict[str, str] | None = None, max_rows: int = 40) -> Path:
    """The one-page internal PDF (the lowest-ranked rows drop until it fits one page)."""
    from engine.streams.base import render_table_pdf
    from engine.streams.s3_surplus_overages import page_count
    c = digest.counts
    sub = (f"Internal: sheriff-sale equity queue · {digest.day:%B %-d, %Y} · {c.get('tier_a', 0)} tier A, "
           f"{c.get('tier_b', 0)} tier B · {c.get('urgent', 0)} urgent (sale within {URGENT_DAYS} days or "
           f"{URGENT_ADJOURNMENTS_LEFT} or fewer adjournments left, listed first)")
    notes = [
        "*Equity estimate = MOD-IV net value / (Chapter 123 average ratio / 100), less the payoff and the prior liens "
        "the notice says the sale is subject to. Tier A >= $150,000, B >= $75,000. Condo / townhouse units and "
        "partial-payoff foreclosures (payoff under 25% of the equalized value: association, municipal or second-lien) "
        "are tier C and not listed. Public-record screening for ranking, not an appraisal or an opinion of value.",
        "Adjournments left = 5 - used (N.J.S.A. 2A:17-36: 2 debtor, 2 lender, 1 agreed; more only by court order). "
        "No defendant or owner names; the plaintiff only when it is an entity; addresses on a Daniel's Law / stop list "
        "show as lead #<id>.",
    ]
    box = ("<b>Internal only.</b> presumed_exempt: " + QUEUE_GUIDANCE["presumed_exempt"] + ". frfpa_letters_only: "
           + QUEUE_GUIDANCE["frfpa_letters_only"] + ". Foreclosure Rescue Fraud Prevention Act, N.J.S.A. 46:10B-53 to "
           "-68: owners are reached only by letters you approve (manage.py mail-merge).")
    kept = list(digest.rows[:max_rows])
    while True:
        render_table_pdf(path, title="Sheriff-sale equity queue", subtitle=sub, head=HEAD,
                         rows=[r.cells(i) for i, r in enumerate(kept, 1)], notes=notes, box=box,
                         footer=["Internal report from the research desk (for you only; not for forwarding)."],
                         col_widths=WIDTHS, write_sample=False)
        if len(kept) <= 1 or page_count(path) <= 1:
            return path
        kept = kept[:-1]


# -- the once-a-day hook ------------------------------------------------------------------------------------------
def daily_tick(now: datetime, *, smtp_factory: Any = None, send: bool = True) -> dict[str, int]:
    """Called by swarm_firm.tick (one hook). Once a day it builds the digest and mails the PDF to the operator's own
    inbox as "[njw-sheriff] <date>". Counts only come back: {sheriff_tier_a, sheriff_tier_b, sheriff_digest_mailed}.
    Nothing is recorded as done until the mail went out (no Gmail set up = it tries again next run); a day with no
    tier A / B sale is recorded without a mail. Never raises: the firm tick goes on whatever happens here."""
    from db.database import session_scope
    day = now.date()
    try:
        with session_scope() as s:
            row = s.get(SwarmState, STATE_KEY)
            if row is not None and (row.value_json or {}).get("day") == day.isoformat():
                return {}
            digest = build_digest(s, now)
        out = {"sheriff_tier_a": digest.counts["tier_a"], "sheriff_tier_b": digest.counts["tier_b"],
               "sheriff_digest_mailed": 0}
        if not send:
            return out
        mailed = 0
        if digest.rows:
            from engine import human_copy as hc
            from engine import swarm_firm
            with tempfile.TemporaryDirectory() as tmp:
                path = render_pdf(Path(tmp) / f"sheriff_equity_queue_{day:%Y-%m-%d}.pdf", digest, hc.operator())
                mailed = swarm_firm.mail_internal("sheriff", "Sheriff-sale equity queue", [path], now, smtp_factory)
            if not mailed:
                return out
        with session_scope() as s:
            row = s.get(SwarmState, STATE_KEY)
            val = {"day": day.isoformat(), "tier_a": digest.counts["tier_a"], "tier_b": digest.counts["tier_b"]}
            if row is None:
                s.add(SwarmState(key=STATE_KEY, value_json=val))
            else:
                row.value_json = val
        out["sheriff_digest_mailed"] = mailed
        return out
    except Exception:                                        # noqa: BLE001 - a report never stops the firm tick
        log.exception("sheriff digest failed")
        return {}
