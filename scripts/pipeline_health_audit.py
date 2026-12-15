"""One-command pipeline health audit (2026-11-19): `python scripts/pipeline_health_audit.py [--json] [--only a,b] [--db PATH]`.

It answers, in one table, "is the outbound pipeline still doing what the operator's rules say?" and exits 1 when any check
FAILs (0 otherwise, WARN included). Nothing here touches the network, Gmail, Google or the operator's real database:

* With no `--db` a throwaway SQLite world is built in a temp folder from invented data (an Asbury Park house with an
  invented seller contract price, a listing agent, partners with phones, a scouted house) and deleted at the end.
* With `--db PATH` the same temp world still runs every check, and checks (c) and (d) additionally scan the live offers
  in that database READ-ONLY (SQLite `mode=ro`): the real seller price of each deal against its rendered partner teaser
  and memo. Only counts reach the output, never an address, name or price.
* Settings are the committed `config/settings.yaml` (plus the operator's `settings.local.yaml` when one exists), re-read
  fresh, so a test's pins cannot hide a production gate (`live_rules`).

Checks (id, letter):
  caps (a)           110 clean external e-mails a day fit: no cap below the plan, the cold clock and window reach it
  can_contact (b)    every outbound send entrypoint reaches `contact_guard.can_contact` (or is mapped, with a reason)
  seller_leak (c)    no seller contract price or fee in any buyer-facing copy (teaser, memos, launchpad texts)
  attendance (d)     no "I will walk / meet / visit it" wording in any template the desk renders
  states (e)         IL / OK / SC refused everywhere; the supported states are exactly NJ NY PA FL TX GA OH IN (NC WI MS)
  jv_pdf (f)         the JV buyout PDF prints the exact fee, contract price and all-in for each partner
  public_docs (g)    no fee ladder / maximum-offer figure in tracked docs, config, CLAUDE.md; private folders ignored
  sender_pool (h)    with one mailbox configured the sender pool is a no-op
  internal_mail (i)  self-mails ([njw-...], the operator's own address) are never counted as external sends

Each check is a small function returning (status, evidence); the table prints one line per check.
"""
from __future__ import annotations

import argparse
import ast
import base64
import contextlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASS, WARN, FAIL = "PASS", "WARN", "FAIL"

# The plan. Until 2026-11-20 (CLAUDE.md "The scale-up: 110 cold e-mails a day") it was 80 listing-agent openers + 30 partner /
# buyer notes. The operator turned the NJ cold openers off for good (desk.yml DAILY_OPENERS "0"); national cold mail runs on the
# Mac (scripts/national_autopilot.py, its own 45-a-day cap), so the cloud desk's plan is the partner / buyer notes only.
PLAN = {"openers": 0, "partners": 30, "total": 30}

# Invented numbers for the throwaway world. Chosen so no rounded figure in a buyer text can equal the seller price or a fee.
SELLER_PRICE = 473_900
FEES = (10_000, 15_000, 20_000, 25_000)
ARV, REHAB, TAXES = 780_000, 58_000, 9_000
INVENTED_PHONES = {"waterfall": "(732) 555-0111", "price": "(732) 555-0112", "corridor": "(732) 555-0113",
                   "checkin": "(732) 555-0114", "locked": "(732) 555-0115"}


@dataclass
class Result:
    check: str
    title: str
    status: str
    evidence: str

    def as_dict(self) -> dict[str, str]:
        return {"check": self.check, "title": self.title, "status": self.status, "evidence": self.evidence}


# =====================================================================================================================
# environment: fresh settings, a throwaway database, quiet logging
# =====================================================================================================================
@contextlib.contextmanager
def live_rules() -> Iterator[None]:
    """The committed rules, whatever a caller has pinned: `settings()` is re-read from config/ (a test's autouse pins, such as
    quiet hours off or throughput off, would otherwise hide a production gate) and the quant negotiation block is reloaded
    from config/nj_deal_costs.yaml. Everything is put back on exit."""
    import yaml

    from core.config import load_settings, settings
    from engine import quant_pricing as qp
    cur = settings()
    saved = dict(cur)
    costs = qp.costs()
    saved_neg = costs.get("negotiation")
    try:
        fresh = load_settings()
        cur.clear()
        cur.update(fresh)
        try:
            costs["negotiation"] = (yaml.safe_load(qp.COSTS_FILE.read_text()) or {}).get("negotiation") or {}
        except (OSError, yaml.YAMLError):
            pass
        yield
    finally:
        cur.clear()
        cur.update(saved)
        if saved_neg is not None:
            costs["negotiation"] = saved_neg


@contextlib.contextmanager
def env_set(**values: str | None) -> Iterator[None]:
    old = {k: os.environ.get(k) for k in values}
    try:
        for k, v in values.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@contextlib.contextmanager
def quiet_logs() -> Iterator[None]:
    prev = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        yield
    finally:
        logging.disable(prev)


@contextlib.contextmanager
def operator_identity() -> Iterator[None]:
    """An invented operator (name, company, phone, e-mail, postal address) and SMTP_USER, for rendering copy."""
    from core.config import Section, settings
    cur = settings()
    saved = cur.get("operator")
    cur["operator"] = Section({**dict(saved or {}), "name": "Jordan Operator", "company_name": "Garden State Home Buyers LLC",
                               "phone": "908-555-0100", "email": "jordan@example.test",
                               "mailing_address": "PO Box 10, Edison, NJ 08817"})
    try:
        with env_set(SMTP_USER="jordan@example.test"):
            yield
    finally:
        if saved is None:
            cur.pop("operator", None)
        else:
            cur["operator"] = saved


@contextlib.contextmanager
def database_at(url: str) -> Iterator[Any]:
    """Point the process-wide engine (`db.database`) at `url`, create the schema, and yield a Session; restores the previous
    engine on exit. Nothing the audit does can reach the operator's own `wholesaling.db`."""
    import db.database as database
    from sqlalchemy.orm import Session
    saved = (database._engine, database._SessionFactory)
    with env_set(WHOLESALING_DATABASE_URL=url):
        database._engine = None
        database._SessionFactory = None
        try:
            eng = database.init_db(url)
            session = Session(eng, expire_on_commit=False)
            try:
                yield session
            finally:
                session.close()
                eng.dispose()
        finally:
            database._engine, database._SessionFactory = saved


@contextlib.contextmanager
def engine_active(world: "World") -> Iterator[None]:
    """Make the world's engine the process-wide one again (a world built earlier, reused by later checks)."""
    import db.database as database
    from sqlalchemy.orm import sessionmaker
    saved = (database._engine, database._SessionFactory)
    with env_set(WHOLESALING_DATABASE_URL=str(world.engine.url)):
        database._engine = world.engine
        database._SessionFactory = sessionmaker(bind=world.engine, expire_on_commit=False, future=True)
        try:
            yield
        finally:
            database._engine, database._SessionFactory = saved


@contextlib.contextmanager
def readonly_deals(path: Path) -> Iterator["RealDeals"]:
    """A READ-ONLY session on a real database (SQLite mode=ro: a write raises). It is not made the process-wide engine."""
    from urllib.parse import quote

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    eng = create_engine(f"sqlite:///file:{quote(str(path))}?mode=ro&uri=true", future=True,
                        connect_args={"check_same_thread": False})
    session = Session(eng, expire_on_commit=False)
    try:
        yield RealDeals(session)
    finally:
        session.close()
        eng.dispose()


# =====================================================================================================================
# the throwaway world
# =====================================================================================================================
def _mk_lead(session: Any, n: int, *, list_price: float, primary_source: str = "stale_listing", **prop_kw: Any) -> Any:
    """A listed house with a valuation (a minimal copy of tests/factories.make_lead: scripts never import the test suite)."""
    from datetime import date

    from db.models import SignalType, Valuation
    from db.repository import ensure_lead, upsert_property, upsert_signal
    data = {"parcel_id": f"MONMOUTH-1304-{n}-1", "county": "Monmouth", "municipality": "ASBURY PARK CITY", "mun_code": "1304",
            "street_address": f"{n} AUDIT ST", "city": "Asbury Park", "zip_code": "07712", "property_class": "2",
            "dwellings": 2, "year_built": 1925, "assessed_total": 200000, "annual_taxes": TAXES,
            "last_sale_date": date(1995, 1, 1), "last_sale_price": 90000, "lat": 40.22, "lon": -74.01,
            "estimated_value": 400000, "beds": 4, "baths": 2, "sqft": 1900}
    data.update(prop_kw)
    prop, _ = upsert_property(session, data, source="audit")
    upsert_signal(session, prop, signal_type=SignalType.STALE_LISTING, source="homeharvest", source_ref=f"AUD{n}",
                  raw_metadata_json={"days_on_market": 140, "list_price": list_price, "keywords": ["as-is"],
                                     "listing_agent": "Pat Agent", "listing_agent_phone": "9735550100"})
    lead, _ = ensure_lead(session, prop, primary_source=primary_source)
    a = {"arv_before_tax_drag": ARV, "frfpa_applies": False, "valued_on": date.today().isoformat(),
         "quant": {"arv": ARV, "repairs": REHAB, "annual_taxes_used": TAXES, "buyer_max": 500_000}}
    session.add(Valuation(property=prop, arv_estimate=ARV, as_is_value=400000, est_repair_cost=REHAB, rehab_tier="MEDIUM",
                          target_assignment_fee=30000, mao_conservative=260000, mao_aggressive=285000, anchor_offer=228800,
                          confidence_score=80, verdict="STRONG", debt_estimate=None, deal_spread=110000, is_current=True,
                          assumptions_json=a, comp_count=4,
                          comps_json=[{"address": f"{9 + i} Comp St, Asbury Park 07712", "sold_price": 700000 + 10000 * i,
                                       "sold_date": "2026-08-01", "sqft": 1700, "distance_mi": 0.2 + 0.05 * i,
                                       "bucket": "renovated" if i < 2 else "middle"} for i in range(4)]))
    session.flush()
    session.refresh(prop)
    return lead


def _agent(session: Any, lead: Any, name: str, email: str, phone: str | None) -> Any:
    from db.models import ContactType
    from db.repository import upsert_contact
    c, _ = upsert_contact(session, lead=lead, contact_type=ContactType.LISTING_AGENT, source="audit", name=name, phone=phone,
                          email=email, company="Garden Realty")
    session.flush()
    session.refresh(lead)
    return c


@dataclass
class World:
    """The throwaway database and the invented deal in it."""
    session: Any
    tmp: Path
    engine: Any = None
    lead: Any = None                    # the deal with a known seller contract price (SELLER_PRICE)
    agent_lead: Any = None              # a second listed house (the listing-agent templates)
    scouted: Any = None                 # an operator-scouted house (the launchpad's agent section)
    blocked_leads: dict[str, Any] = field(default_factory=dict)
    targets: dict[str, Any] = field(default_factory=dict)
    queued: dict[str, str] = field(default_factory=dict)      # label -> body of rows the real queue paths wrote
    held: dict[str, Any] = field(default_factory=dict)        # label -> FirmOutbox row (the JV hold)
    now_et: datetime | None = None
    notes: list[str] = field(default_factory=list)
    cache: dict[str, Any] = field(default_factory=dict)       # renders that write rows run once

    def set_fees(self, default: float, locked: dict[str, float] | None = None) -> None:
        from engine import deal_locks as dl
        dl.set_partner_fees(self.session, self.lead.id, default=default, locked=locked)
        self.session.flush()


def build_world(session: Any, tmp: Path) -> World:
    """Invented data only. Must run inside `live_rules()` + `operator_identity()` + a `database_at(...)` session."""
    from zoneinfo import ZoneInfo

    from db.models import FirmReply, Interaction, utcnow
    from engine import deal_locks as dl
    from engine import firm_outbox as fo
    w = World(session=session, tmp=tmp, engine=session.get_bind())
    now = utcnow()
    w.now_et = datetime.now(ZoneInfo("America/New_York")).replace(hour=11, minute=0, second=0, microsecond=0)
    # -- the deal: our written offer is the (invented) seller contract price -----------------------------------------
    lead = _mk_lead(session, 101, list_price=539_000)
    lead.offer_amount = SELLER_PRICE
    lead.last_contact_at = now - timedelta(hours=1)
    lead.property.raw_json = {**(lead.property.raw_json or {}), "mls_number": "22632788"}
    _agent(session, lead, "Stacy Lister", "stacy@listbroker.example", "7325550100")
    session.add(Interaction(lead_id=lead.id, channel="email", outcome="OFFER_SENT_TO_AGENT", occurred_at=now - timedelta(days=2)))
    w.lead = lead
    # -- a second listed house for the listing-agent templates (no offer yet) --------------------------------------------
    w.agent_lead = _mk_lead(session, 102, list_price=385_000, lat=40.221)
    _agent(session, w.agent_lead, "Pat Agent", "pat@broker.example", "9735550100")
    # -- an operator-scouted house (the launchpad's listing-agent section) ----------------------------------------------
    w.scouted = _mk_lead(session, 103, list_price=530_000, primary_source="operator", lat=40.222)
    _agent(session, w.scouted, "Dana Scout", "dana@scoutbroker.example", "7325550177")
    # -- leads in the blocked states, otherwise identical to the deal ----------------------------------------------------
    zips = {"IL": "60601", "OK": "73101", "SC": "29401"}
    for i, (st, z) in enumerate(zips.items()):
        b = _mk_lead(session, 110 + i, list_price=539_000, county="Cook" if st == "IL" else "Sample", state_code=st,
                     zip_code=z, municipality="SAMPLE", city="Sampleton", lat=40.23 + i / 100)
        b.offer_amount = SELLER_PRICE
        w.blocked_leads[st] = b
    # -- partners ---------------------------------------------------------------------------------------------------------
    def target(key: str, email: str, name: str, county: str, **data: Any) -> Any:
        t = fo.upsert_target(session, kind="flipper", stream="s1", email=email, name=name, county=county,
                             phone=INVENTED_PHONES.get(key), data={"state": "NJ", **data})
        w.targets[key] = t
        return t

    signed = {"nda_signed": 1}
    target("waterfall", "will@audit-buyers.example", "Will Waterfall", "Monmouth", **signed)
    target("price", "pam@audit-buyers.example", "Pam Price", "Monmouth", **signed)
    target("corridor", "cal@audit-buyers.example", "Cal Corridor", "Middlesex", **signed)
    target("checkin", "chip@audit-buyers.example", "Chip Checkin", "Monmouth", **signed, pitched_leads=[lead.id])
    target("locked", "lou@audit-buyers.example", "Lou Locked", "Monmouth", **signed, pitched_leads=[lead.id])
    target("jvnew", "nina@audit-buyers.example", "Nina New", "Monmouth", **signed, pitched_leads=[lead.id])
    session.flush()
    for key in ("price", "corridor", "locked", "jvnew"):
        t = w.targets[key]
        session.add(FirmReply(message_id=f"<{key}@audit-buyers.example>", target_id=t.id, stream="s1", from_email=t.email,
                              subject="As-is deals", status="answered", body_text="I agree to the terms."))
    # a CONFIRMED window the launchpad still counts: the next Thursday after today (a fixed date goes stale: 2026-11-19 passed and the audit then "lost" the buyer walkthrough line)
    from datetime import date as _d, timedelta as _td
    _thu = _d.today() + _td(days=(3 - _d.today().weekday()) % 7 or 7)
    dl.set_walkthrough(session, lead.id, f"Thu {_thu.isoformat()} 14:00", "Stacy Lister", f"{(_thu - _td(days=1)).isoformat()} 16:22")
    w.set_fees(20_000, locked={w.targets["locked"].email: 10_000})
    session.flush()
    return w


# =====================================================================================================================
# rendering: every buyer-facing and agent-facing template, with the reason each could not be built
# =====================================================================================================================
@dataclass
class Rendered:
    texts: dict[str, str] = field(default_factory=dict)
    skipped: dict[str, str] = field(default_factory=dict)

    def add(self, label: str, *parts: Any) -> None:
        text = "\n".join(str(p) for p in parts if p)
        if text.strip():
            self.texts[label] = text

    def attempt(self, label: str, fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except Exception as exc:                       # noqa: BLE001 - a template that cannot be built is reported, not hidden
            self.skipped[label] = f"{type(exc).__name__}: {str(exc)[:60]}"
            return None


def _patched_contracts(tmp: Path) -> contextlib.AbstractContextManager[None]:
    """contracts writes to deals/ by default; the audit writes only under its own temp folder."""
    @contextlib.contextmanager
    def cm() -> Iterator[None]:
        from engine import contracts
        orig_dir, orig_pdf = contracts.DEALS_DIR, contracts.generate_partner_buyout_agreement_pdf

        def pdf(*args: Any, **kw: Any) -> Path:
            kw.setdefault("out_dir", tmp / "partners")
            return orig_pdf(*args, **kw)

        contracts.DEALS_DIR = tmp / "deals"
        contracts.generate_partner_buyout_agreement_pdf = pdf
        try:
            yield
        finally:
            contracts.DEALS_DIR, contracts.generate_partner_buyout_agreement_pdf = orig_dir, orig_pdf
    return cm()


def render_buyer_copy(w: World, fee: float, locked: dict[str, float] | None = None) -> Rendered:
    """The buyer-facing text for one fee tier: partner teaser, waterfall memo (the renderer behind the price memo and the
    corridor memo too), and every launchpad buyer row text."""
    from engine import firm_outbox as fo
    from engine import partner_blast as pb
    from scripts import sms_launchpad as sl
    s = w.session
    w.set_fees(fee, locked)
    r = Rendered()
    spec = r.attempt(f"teaser@{int(fee)}", lambda: pb.auto_spec(w.lead, "pof"))
    if spec:
        r.add(f"teaser@{int(fee)}", spec["subject"], spec["buyer_body"], spec["agent_body"], spec["summary"])
    elif spec is None and f"teaser@{int(fee)}" not in r.skipped:
        r.skipped[f"teaser@{int(fee)}"] = "auto_spec returned None (economics gate)"
    for key in ("waterfall", "locked"):
        memo = r.attempt(f"memo-{key}@{int(fee)}", lambda k=key: fo.waterfall_memo(s, w.targets[k], lead_ids={w.lead.id}))
        r.add(f"memo-{key}@{int(fee)}", memo)
        if not memo and f"memo-{key}@{int(fee)}" not in r.skipped:
            r.skipped[f"memo-{key}@{int(fee)}"] = "no memo built"
    rows = r.attempt(f"launchpad@{int(fee)}", lambda: sl.build_rows(s, w.now_et, agents_window="9:15-10:00 AM"))
    for i, row in enumerate(rows or []):
        if row.section == "buyers":
            r.add(f"launchpad-buyer{i}@{int(fee)}", row.text)
    return r


def render_queue_paths(w: World) -> Rendered:
    """The buyer copy that goes through the real queue paths once: the price memo (watch_price + notify_priced), the
    corridor memo (dispatch_corridor_memos) and the held JV agreement note (deal_match). Written once per world."""
    if "queue" in w.cache:
        return w.cache["queue"]
    w.cache["queue"] = _render_queue_paths(w)
    return w.cache["queue"]


def _render_queue_paths(w: World) -> Rendered:
    from core.config import settings
    from db.models import FirmOutbox, FirmReply, utcnow
    from engine import firm_outbox as fo
    s = w.session
    r = Rendered()
    w.set_fees(20_000, {w.targets["locked"].email: 10_000})
    fo.watch_price(s, w.lead.id, [w.targets["price"].email])
    rf = dict(settings().get("research_firm") or {})
    rf["dispatch_since"] = (utcnow() - timedelta(days=1)).isoformat(timespec="minutes")
    settings()["research_firm"] = rf
    r.attempt("price-memo", lambda: fo.notify_priced(s))
    r.attempt("corridor-memo", lambda: fo.dispatch_corridor_memos(s))
    s.flush()
    for row in s.query(FirmOutbox).filter(FirmOutbox.key.like("memo:%")).all():
        who = next((k for k, t in w.targets.items() if t.id == row.target_id), "?")
        r.add(f"queued-memo-{who}", row.subject, row.body)
        w.queued[f"memo-{who}"] = row.body
    if not any(k.startswith("queued-memo-price") for k in r.texts):
        r.skipped.setdefault("price-memo", "notify_priced queued nothing")
    if not any(k.startswith("queued-memo-corridor") for k in r.texts):
        r.skipped.setdefault("corridor-memo", "dispatch_corridor_memos queued nothing")
    # the JV hold in a signed partner's thread (the locked partner and a new buyer)
    for key in ("locked", "jvnew"):
        t = w.targets[key]
        row = s.query(FirmReply).filter(FirmReply.target_id == t.id).one()
        row.body_text = "I'd like to walk it, POF attached."
        mail = SimpleNamespace(message_id=f"<walk-{key}@audit>", subject="Re: deals", from_email=t.email,
                               text=row.body_text, in_reply_to=row.message_id, references=[row.message_id])
        ok = r.attempt(f"jv-hold-{key}", lambda t=t, row=row, mail=mail: fo.deal_match(s, t, row, mail))
        held = s.query(FirmOutbox).filter(FirmOutbox.key == f"jvdoc:<walk-{key}@audit>").first()
        if held is not None:
            w.held[key] = held
            r.add(f"jv-hold-{key}", held.subject, held.body)
        elif ok is not True:
            r.skipped.setdefault(f"jv-hold-{key}", "deal_match built no agreement")
    return r


def render_agent_copy(w: World) -> Rendered:
    """Templates addressed to listing agents, sellers and the operator: opener, nudge, Touch 2, showing answer, the walkthrough
    answers, the call brief and block script, battle cards, the virtual inspector, the contract documents, the launchpad's
    listing-agent texts. Written once per world (the call brief adds an interaction)."""
    if "agent" in w.cache:
        return w.cache["agent"]
    w.cache["agent"] = _render_agent_copy(w)
    return w.cache["agent"]


def _render_agent_copy(w: World) -> Rendered:
    from engine import agent_outreach as ao
    from engine import autopilot
    from engine import call_sheet as cs
    from engine import contracts
    from engine import disposition as dp
    from engine import gcal_sync as gs
    from engine import human_copy as hc
    from engine import reply_negotiator as rn
    from engine import virtual_inspector as vi
    from engine.scripts import build_battle_card, render_markdown
    from scripts import sms_launchpad as sl
    s = w.session
    r = Rendered()
    lead = w.agent_lead
    opener = r.attempt("opener", lambda: ao.build_opener(lead))
    if opener is not None:
        r.add("opener", opener.subject, opener.email_body, opener.sms_text, "\n".join(opener.phone_script or []))
        nudge = r.attempt("nudge", lambda: autopilot.followup_packet(lead, opener))
        if nudge is not None:
            r.add("nudge", nudge.subject, nudge.email_body, nudge.sms_text, "\n".join(nudge.phone_script or []))
    for label, flags in (("touch2", {"AVAILABLE"}), ("showing", {"AVAILABLE", "ASKS_SHOWING"})):
        pk = r.attempt(label, lambda f=flags: ao.build_packet(lead, session=s, generate_loi=False, reply_flags=set(f)))
        if pk is not None:
            r.add(label, pk.subject, pk.email_body, pk.sms_text, "\n".join(pk.phone_script or []))
    offer_lead = w.lead
    for label, text in (("walk-tenants", "Hi,\nI'm around. I just need 24 hours notice for the tenants to let us in. I\nhave a few "
                                         "appts on my calendar but I'm sure we can work it out."),
                        ("walk-anytime", "Hello,\nAny time this week.  Sorry for the delay in responding to you.\nConnie"),
                        ("showing-q", "Yes, it is still available. Are you interested in seeing it?")):
        an = r.attempt(label, lambda t=text: rn.analyze(s, offer_lead, t))
        if an is not None:
            r.add(label, an.reply_text, an.sms_text, "\n".join(an.actions or []))
    # call brief and block script
    from db.models import Interaction
    agent = next((c for c in lead.contacts if c.contact_type == "LISTING_AGENT"), None)
    if agent is not None:
        sent = w.now_et.replace(tzinfo=None) - timedelta(hours=47)
        s.add(Interaction(lead_id=lead.id, contact_id=agent.id, channel="email_smtp", outcome="AGENT_FOLLOWUP_SENT",
                          occurred_at=sent, next_followup_at=sent + timedelta(hours=48),
                          debrief_json={"packet": {"kind": "fact_check"}}))
        lead.next_followup_at = sent + timedelta(hours=48)
        s.flush()
        events = r.attempt("call-brief", lambda: gs.followup_events(s, lead, sent + timedelta(hours=1)))
        for i, d in enumerate(events or []):
            r.add(f"call-brief{i}", (d.body or {}).get("description"))
    r.add("block-script", "\n".join(r.attempt("block-script", lambda: cs.block_script("A", s)) or []))
    for label, ld in (("battle-card-agent", lead), ("battle-card-offer", w.lead)):
        card = r.attempt(label, lambda ld=ld: build_battle_card(ld))
        if card is not None:
            r.add(label, render_markdown(card), *[o.response for o in card.objections])
    msgs = r.attempt("virtual-requests", lambda: vi.request_messages("1 Test St, Asbury Park", "seller"))
    if msgs:
        r.add("virtual-requests", *msgs.values())
    r.add("virtual-agent-sms", (r.attempt("virtual-agent", lambda: vi.request_messages("1 Test St", "agent")) or {}).get("sms_agent"))
    r.add("access-request", r.attempt("access-seller", lambda: dp.access_request(lead, "seller")),
          r.attempt("access-agent", lambda: dp.access_request(lead, "agent")))
    # the LOI as the seller / agent reads it
    gen = r.attempt("loi", lambda: contracts.generate(s, w.lead, "loi", price=float(SELLER_PRICE), out_root=w.tmp / "deals"))
    if gen is not None:
        r.add("loi", *[p.read_text(errors="ignore") for p in gen.paths if p.suffix in (".md", ".html")])
    # the launchpad's agent-section texts and the standard lines
    rows = r.attempt("launchpad-agents", lambda: sl.build_rows(s, w.now_et, agents_window="9:15-10:00 AM"))
    for i, row in enumerate(rows or []):
        if row.section == "agents":
            r.add(f"launchpad-agent{i}", row.text)
    r.add("standard-lines", hc.buyer_walk_line("Thursday at 2:00 PM"), hc.walk_sentence(), hc.agent_showing_line(),
          hc.walk_clause(), hc.walk_clause(True))
    return r


# =====================================================================================================================
# matching helpers
# =====================================================================================================================
def amount_patterns(n: float, *, million: bool = False) -> list[re.Pattern[str]]:
    """Every way a dollar amount might be printed: 473900, 473,900, $473.9K, 474K / 473K, 474,000 / 473,000."""
    n = int(round(n))
    pats = [rf"(?<![\d,.])(?:{n:,}|{n})(?![\d])"]
    for k in {n // 1000, round(n / 1000)}:
        pats.append(rf"(?<![\d,.])\$?{k}(?:,000|[kK])(?![\w])")
    pats.append(rf"(?<![\d,.])\$?{n / 1000:.1f}[kK](?![\w])")
    return [re.compile(p) for p in pats]


def find_amount(text: str, n: float) -> str | None:
    for rx in amount_patterns(n):
        m = rx.search(text or "")
        if m:
            return m.group(0)
    return None


def attendance_hits(text: str) -> str | None:
    """The first phrase in `text` that `human_copy.ATTENDANCE_RE` reads as the operator attending a property, or None."""
    import html

    from engine import human_copy as hc
    m = hc.ATTENDANCE_RE.search(html.unescape(text or ""))
    return m.group(0) if m else None


# =====================================================================================================================
# (a) daily-cap reachability
# =====================================================================================================================
def effective_openers() -> tuple[int, str]:
    """DAILY_OPENERS as the live desk runs it: the environment, else the value desk.yml sets, else the plan's 80."""
    raw = os.environ.get("DAILY_OPENERS")
    if raw not in (None, ""):
        try:
            return int(str(raw)), "env"
        except ValueError:
            return 0, "env (not a number)"
    desk = ROOT / ".github" / "workflows" / "desk.yml"
    try:
        m = re.search(r'^\s*DAILY_OPENERS:\s*"?(\d+)"?', desk.read_text(), re.M)
    except OSError:
        m = None
    if m:
        return int(m.group(1)), "desk.yml"
    return PLAN["openers"], "plan default"


def cold_window() -> tuple[float, float]:
    """The hours (Eastern, decimal) cold e-mail can actually go: the desk's send hours narrowed to contact_guard's quiet window
    when quiet hours are on. Computed here, not read from throughput.pace_window, which ignores quiet hours when
    `throughput.enabled` is false while the drip and `deliver` still stop at 6:30 PM."""
    from core.config import settings
    from engine import cold_guard, contact_guard
    lo, hi = cold_guard.send_window()
    start, end = float(lo), float(hi)
    if (settings().get("contact_guard") or {}).get("quiet_hours", True):
        a, b = contact_guard.window(False)
        start, end = max(start, a.hour + a.minute / 60), min(end, b.hour + b.minute / 60)
    return start, end


def check_caps() -> tuple[str, str]:
    """From settings: do the day's caps, the rolling limits and the shared cold clock let 110 clean external e-mails go
    between the first and last cold send of the day? A "plan cap" (the daily openers, the partner notes, their sum) may EQUAL
    the plan; a capacity limit (cold 24 h limit, Gmail ceiling, the clock) is WARN inside 10% of the plan and FAIL below it."""
    from core.config import settings
    from engine import cold_guard
    from engine import throughput as tp
    openers, src = effective_openers()
    problems: list[str] = []
    warns: list[str] = []
    with env_set(DAILY_OPENERS=str(openers)):
        caps = tp.daily_cap()
        cold, gmail = tp.cold_limit(), tp.gmail_ceiling()
        start, end = cold_window()
        lo, hi = cold_guard.gap_minutes()
        mean_gap = (lo + hi) / 2
        clocked = cold_guard.shared_clock()
    window_min = max(0.0, (end - start) * 60)
    capacity = int(window_min / mean_gap) if (clocked and mean_gap > 0) else None
    for name, have, plan in (("openers", caps["openers"], PLAN["openers"]), ("partner notes", caps["partners"], PLAN["partners"]),
                             ("daily total", caps["total"], PLAN["total"])):
        if have < plan:
            problems.append(f"{name} cap {have} < plan {plan}")
    for name, have, plan in (("cold 24h limit", cold, PLAN["openers"]), ("Gmail ceiling", gmail, PLAN["total"]),
                             ("cold clock capacity", capacity, PLAN["total"])):
        if have is None:
            continue
        if have < plan:
            problems.append(f"{name} {have} < plan {plan}")
        elif have < plan * 1.10:
            warns.append(f"{name} {have} is within 10% of plan {plan}")
    if end <= start:
        problems.append(f"cold window {start:g}-{end:g} h is empty")
    ev = (f"openers {caps['openers']}/{PLAN['openers']} ({src}), partners {caps['partners']}/{PLAN['partners']}, "
          f"cold24h {cold}, gmail {gmail}, clock "
          + (f"{capacity} sends in {window_min / 60:.1f} h at {mean_gap:.1f} min gap" if capacity is not None else "off")
          + f" [outreach.daily_email_limit {(settings().get('outreach') or {}).get('daily_email_limit')}]")
    if problems:
        return FAIL, "; ".join(problems) + " | " + ev
    if warns:
        return WARN, "; ".join(warns) + " | " + ev
    return PASS, ev


# =====================================================================================================================
# (b) can_contact coverage (static: ast over the source files)
# =====================================================================================================================
@dataclass(frozen=True)
class Entry:
    """One outbound entrypoint. `follow` = named helpers whose bodies count as the entrypoint's (each is a documented hop);
    `queues_to` = the entrypoint only queues and the named consumer sends; `operator` = an operator-initiated path."""
    ref: str                                           # "relative/path.py::function"
    why: str                                           # one line: what it is
    follow: tuple[str, ...] = ()
    queues_to: str | None = None
    operator: bool = False
    selector: bool = False                             # picks who gets mail; the sender it feeds applies the quiet hours


# The explicit map. Every function that can put a message on the wire is either an ENTRYPOINT here (it must reach
# contact_guard.can_contact, directly or through the listed hops), a TRANSPORT (its caller is gated), or a SELF-MAIL (always
# to the operator's own inbox: reports, holds, bundles, never a counterparty).
ENTRYPOINTS: tuple[Entry, ...] = (
    Entry("engine/firm_outbox.py::send_due", "the firm outbox (partner / buyer notes, B2B, answers in a thread): every row"),
    Entry("engine/gv_bridge.py::queue_or_send_gv_reply", "an answer to a text (Google Voice relay)"),
    Entry("scripts/sms_launchpad.py::build_rows", "operator-initiated text list (human=True): the operator copies and sends by hand",
          operator=True),
    Entry("engine/partner_blast.py::queue", "partner / buyer blast: only queues FirmOutbox rows",
          queues_to="engine/firm_outbox.py::send_due"),
    Entry("engine/partner_blast.py::auto_run", "automatic partner notes: queues through partner_blast.queue",
          follow=("engine/partner_blast.py::queue",), queues_to="engine/firm_outbox.py::send_due"),
    Entry("engine/agent_outreach.py::deliver", "the listing-agent mailer: every opener, offer, nudge and answer to an agent"),
    Entry("engine/gmail_autopilot.py::drip_openers", "the opener drip: picks cards, sends through autopilot.send -> deliver",
          follow=("engine/gmail_autopilot.py::pick_cards", "engine/throughput.py::precheck", "engine/agent_outreach.py::deliver")),
    Entry("engine/gmail_autopilot.py::pick_cards", "the deck selection behind the drip and the batch (a selector: sends nothing)",
          selector=True),
)
# Transport helpers: they send, but only a gated caller reaches them (the caller is an ENTRYPOINT above).
TRANSPORTS = {"engine/gv_bridge.py::send_via_gmail": "engine/gv_bridge.py::queue_or_send_gv_reply"}
# Self-mails: From = To = the operator's own address (reports, "[njw-...]" holds, bundles, a connection test).
SELF_MAILS = ("engine/cloud_desk.py::_send_self", "engine/cloud_desk.py::_send_self_files",
              "engine/gmail_autopilot.py::test_connection",
              "scripts/autopilot_watchdog.py::send_self")      # the independent watchdog: From = To = the operator's own address, counts / times only
# Standalone Mac-local sender (2026-11-20): no database, so no contact_guard.can_contact. Its transport is exempt only while the
# file still calls every gate listed here (checked below); its own tests are tests/test_national_autopilot.py.
STANDALONE = {"scripts/national_autopilot.py::send_smtp": ("risky_address", "deal_gate", "partner_gate", "lint", "google_block_code", "state_block")}
# What a hand-rolled gate looks like inside an entrypoint that does not call can_contact.
INLINE_GATES = ("quiet", "risky_address", "bounced_emails", "dead_domain", "human_only", "dead_reason", "status_check",
                "stop_reason", "paused", "cold_hold", "delayed", "passed", "domain_dead", "card_locked")
SEND_CALLS = ("send_message", "sendmail", "pick_sender", "smtp_send")
SCAN_DIRS = ("engine", "scripts", "agents", "web", "swarm", "core", "db")
TRANSPORT_FILES = ("engine/sender_pool.py",)           # the pool itself is transport; its callers are scanned


def _read_source(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _func_nodes(tree: ast.AST) -> dict[str, ast.AST]:
    return {n.name: n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def _call_names(node: ast.AST) -> set[str]:
    out: set[str] = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            f = n.func
            if isinstance(f, ast.Name):
                out.add(f.id)
            elif isinstance(f, ast.Attribute):
                out.add(f.attr)
    return out


def _functions_with_calls(tree: ast.AST, names: tuple[str, ...]) -> set[str]:
    """Names of the functions whose OWN body (not a nested def's) calls one of `names`."""
    found: set[str] = set()

    def visit(node: ast.AST, stack: list[str]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, [*stack, child.name])
                continue
            if isinstance(child, ast.Call) and stack:
                f = child.func
                nm = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
                if nm in names:
                    found.add(stack[-1])
            visit(child, stack)

    visit(tree, [])
    return found


def _body_calls(read: Callable[[str], str], ref: str) -> tuple[set[str] | None, str]:
    """(call names in the function, "") or (None, why it could not be read)."""
    path, _, fn = ref.partition("::")
    try:
        tree = ast.parse(read(path), filename=path)
    except (OSError, SyntaxError) as exc:
        return None, f"{path} unreadable ({type(exc).__name__})"
    node = _func_nodes(tree).get(fn)
    if node is None:
        return None, f"{ref} not found (renamed? update ENTRYPOINTS)"
    return _call_names(node), ""


def _py_files(read: Callable[[str], str]) -> list[str]:
    if read is not _read_source:
        return []
    out = []
    for d in SCAN_DIRS:
        out += [str(p.relative_to(ROOT)) for p in sorted((ROOT / d).rglob("*.py"))]
    return out


def check_can_contact(read: Callable[[str], str] | None = None, files: list[str] | None = None) -> tuple[str, str]:
    """Static: parse each entrypoint's source (`read(rel_path) -> text`; tests pass a fake) and confirm it reaches
    `contact_guard.can_contact`. PASS = every entrypoint does, directly, through a documented hop, or by queueing to a gated
    consumer; WARN = an entrypoint has hand-rolled gates (quiet hours + address checks) but not can_contact (named, with the
    gates it has); FAIL = an entrypoint with no gate at all, an unreadable / missing entrypoint, or a send site that is in
    no map (a new way to put mail on the wire that nobody gated)."""
    read = read or _read_source
    files = files if files is not None else _py_files(read)
    fails: list[str] = []
    partial: list[str] = []
    gated: list[str] = []
    calls_cache: dict[str, set[str] | None] = {}

    def calls(ref: str) -> set[str] | None:
        if ref not in calls_cache:
            calls_cache[ref], why = _body_calls(read, ref)
            if calls_cache[ref] is None:
                fails.append(why)
        return calls_cache[ref]

    for e in ENTRYPOINTS:
        own = calls(e.ref)
        if own is None:
            continue
        union = set(own)
        for h in e.follow:
            hc_ = calls(h)
            if hc_ is not None:
                union |= hc_
        short = e.ref.replace("engine/", "").replace("scripts/", "").replace(".py", "")
        if "can_contact" in union:
            gated.append(short)
            continue
        if e.queues_to:
            consumer = calls(e.queues_to)
            sends = [n for n in union if n in SEND_CALLS]
            if consumer is not None and "can_contact" in consumer and "enqueue" in union and not sends:
                gated.append(short + ">" + e.queues_to.split("::")[1])
            else:
                fails.append(f"{short}: queues to {e.queues_to} but "
                             + ("the consumer has no can_contact" if consumer is not None and "can_contact" not in consumer
                                else "it enqueues nothing / sends directly"))
            continue
        inline = sorted(g for g in INLINE_GATES if g in union)
        if (e.selector and inline) or ("quiet" in inline and len(inline) >= 2):
            partial.append(f"{short} (no can_contact; inline: {', '.join(inline)})")
        else:
            fails.append(f"{short}: no can_contact and no usable inline gate ({', '.join(inline) or 'none'})")
    # every send site must be mapped
    known = {e.ref for e in ENTRYPOINTS} | set(TRANSPORTS) | set(SELF_MAILS) | set(STANDALONE)
    for ref, needed in STANDALONE.items():                 # an exemption is only as good as the gates the file still calls
        rel = ref.partition("::")[0]
        try:
            names = _call_names(ast.parse(read(rel), filename=rel))
        except (OSError, SyntaxError):
            names = set()
        missing = [g for g in needed if g not in names]
        if missing:
            fails.append(f"standalone sender {rel} lost its gate(s): {', '.join(missing)}")
    for rel in files:
        if rel in TRANSPORT_FILES or rel.startswith("tests/") or rel == "scripts/pipeline_health_audit.py":
            continue
        try:
            tree = ast.parse(read(rel), filename=rel)
        except (OSError, SyntaxError):
            continue
        for fn in sorted(_functions_with_calls(tree, SEND_CALLS)):
            if f"{rel}::{fn}" not in known:
                fails.append(f"unmapped send site {rel}::{fn}")
    # a transport's caller must be a gated entrypoint
    for transport, caller in TRANSPORTS.items():
        c = calls(caller)
        if c is not None and transport.split("::")[1] not in c:
            fails.append(f"{caller} no longer calls its transport {transport}")
    ev = f"{len(gated)} gated ({', '.join(gated)})"
    if fails:
        return FAIL, "; ".join(fails[:4]) + (f" (+{len(fails) - 4} more)" if len(fails) > 4 else "") + " | " + ev
    if partial:
        return WARN, "no can_contact: " + "; ".join(partial) + " | " + ev
    return PASS, ev + f"; {len(SELF_MAILS)} self-mail, {len(TRANSPORTS)} transport and {len(STANDALONE)} standalone sites mapped"


# =====================================================================================================================
# (c) seller price / fee never in buyer copy
# =====================================================================================================================
def _fee_set(fee: float, locked: dict[str, float] | None) -> set[int]:
    return {int(fee), *(int(v) for v in (locked or {}).values())}


def check_seller_leak(w: World, real: "RealDeals | None" = None) -> tuple[str, str]:
    """Render buyer copy for each fee tier (10 / 15 / 20 / 25K, plus a locked partner at another fee) and the real queue
    paths (price memo, corridor memo, JV hold); FAIL when the seller contract price or a fee appears in any of it."""
    leaks: list[str] = []
    rendered = 0
    skipped: dict[str, str] = {}
    for fee in FEES:
        locked_fee = 10_000 if fee != 10_000 else 15_000
        locked = {w.targets["locked"].email: locked_fee}
        r = render_buyer_copy(w, fee, locked)
        skipped.update(r.skipped)
        for label, text in r.texts.items():
            rendered += 1
            hit = find_amount(text, SELLER_PRICE)
            if hit:
                leaks.append(f"seller price {hit!r} in {label}")
            for f in _fee_set(fee, locked):
                hit = find_amount(text, f)
                if hit:
                    leaks.append(f"fee {hit!r} in {label}")
    q = render_queue_paths(w)
    skipped.update(q.skipped)
    for label, text in q.texts.items():
        rendered += 1
        hit = find_amount(text, SELLER_PRICE)
        if hit:
            leaks.append(f"seller price {hit!r} in {label}")
        for f in (20_000, 10_000):
            hit = find_amount(text, f)
            if hit:
                leaks.append(f"fee {hit!r} in {label}")
    real_note = ""
    if real is not None:
        n_deals, n_texts, real_leaks, real_skips = real.scan_leaks()
        rendered += n_texts
        leaks += [f"real deal: {x}" for x in real_leaks]
        real_note = f"; real DB: {n_deals} deals, {n_texts} texts" + (f", {real_skips} not renderable" if real_skips else "")
    ev = f"{rendered} buyer texts across 4 fee tiers + queue paths" + real_note
    if leaks:
        return FAIL, "; ".join(dict.fromkeys(leaks))[:300] + " | " + ev
    expected = {"price-memo", "corridor-memo"}
    missing = sorted(k for k in skipped if k.split("@")[0] in expected | {"teaser", "launchpad", "memo-waterfall", "memo-locked"}
                     or k.startswith("jv-hold"))
    if rendered < 12 or missing:
        return WARN, f"rendered only {rendered} texts; not built: " + ", ".join(f"{k} ({skipped[k]})" for k in missing[:5]) + " | " + ev
    return PASS, ev


# =====================================================================================================================
# (d) no physical-walkthrough phrasing
# =====================================================================================================================
def check_attendance(w: World, real: "RealDeals | None" = None) -> tuple[str, str]:
    from engine import human_copy as hc
    texts: dict[str, str] = {}
    skipped: dict[str, str] = {}
    r1 = render_buyer_copy(w, 20_000, {w.targets["locked"].email: 10_000})
    r2 = render_queue_paths(w)
    r3 = render_agent_copy(w)
    for r in (r1, r2, r3):
        texts.update(r.texts)
        skipped.update(r.skipped)
    for key, row in w.held.items():                    # the JV agreement itself (its walkthrough clause is the buyer's)
        pdf = _pdf_from_row(row)
        if pdf:
            texts[f"jv-pdf-{key}"] = pdf
    hits = [f"{label}: {attendance_hits(t)!r}" for label, t in texts.items() if attendance_hits(t)]
    # the standard walkthrough lines must exist where a walkthrough is mentioned (the guard is not satisfied by silence)
    line = hc.buyer_walk_line("Thursday at 2:00 PM")
    if not any(line in t for k, t in texts.items() if k.startswith("launchpad-buyer")):
        hits.append("launchpad buyer text lost the standard buyer walkthrough line")
    real_note = ""
    if real is not None:
        n_deals, n_texts, real_hits, _ = real.scan_attendance()
        hits += [f"real deal: {x}" for x in real_hits]
        real_note = f"; real DB: {n_deals} deals, {n_texts} texts"
    ev = f"{len(texts)} templates checked" + real_note
    if hits:
        return FAIL, "; ".join(hits[:4]) + " | " + ev
    core_needed = ("opener", "touch2", "nudge", "showing", "walk-tenants", "call-brief0", "block-script")
    missing = [k for k in core_needed if k not in texts]
    if missing or len(texts) < 20:
        return WARN, "not rendered: " + ", ".join(f"{k} ({skipped.get(k, 'empty')})" for k in missing) + " | " + ev
    return PASS, ev


# =====================================================================================================================
# (e) blocked / unverified states
# =====================================================================================================================
BLOCKED = ("IL", "OK", "SC")
SUPPORTED = ["NJ", "NY", "PA", "FL", "TX", "GA", "OH", "IN", "NC", "WI", "MS"]


def check_states(w: World) -> tuple[str, str]:
    from engine import contracts
    from engine import partner_blast as pb
    from engine import quant_pricing as qp
    from engine import state_rules as sr
    bad: list[str] = []
    if set(sr.blocked_states()) != set(BLOCKED):
        bad.append(f"blocked_states {sorted(sr.blocked_states())} != {list(BLOCKED)}")
    if set(sr.supported_states()) != set(SUPPORTED):
        bad.append(f"supported_states {sr.supported_states()} != {SUPPORTED}")
    order_note = "" if sr.supported_states() == SUPPORTED else " (supported order differs)"
    # a control deal that must pass, so a refusal is about the state and not about the numbers
    good = {"state": "NJ", "address": "1 Audit St", "city": "Asbury Park", "county": "Monmouth", "zip": "07712", "ask": 539_000,
            "arv": ARV, "rehab": REHAB, "max_offer": 453_900, "fee": 20_000, "sqft": 1900, "taxes": TAXES, "units": 2,
            "comps": 4}
    control = sr.verify_deal(good)
    if not control.ok:
        bad.append("control NJ deal does not verify: " + "; ".join(control.reasons)[:80])
    pick_ok = pb.pick(w.session, "Monmouth", 15, now=None, key="audit-control", state="NJ")
    if not pick_ok:
        bad.append("control partner_blast.pick(NJ) found nobody")
    if pb.auto_spec(w.lead, "pof") is None:
        bad.append("control auto_spec(NJ lead) returned None")
    try:
        if contracts.require_state(w.lead) != "NJ":
            bad.append("control require_state(NJ lead) != NJ")
    except Exception as exc:                           # noqa: BLE001
        bad.append(f"control require_state raised {type(exc).__name__}")
    zips = {"IL": "60601", "OK": "73101", "SC": "29401"}
    for st in BLOCKED:
        ok, why = sr.check_state(st)
        if ok or not why:
            bad.append(f"check_state({st}) did not refuse")
        v = sr.verify_deal({**good, "state": st, "zip": zips[st], "county": "Sample"})
        if v.ok or not any("blocked" in x for x in v.reasons):
            bad.append(f"verify_deal({st}) accepted or did not say blocked")
        lead = w.blocked_leads[st]
        try:
            contracts.generate(w.session, lead, "loi", price=float(SELLER_PRICE), out_root=w.tmp / "deals")
            bad.append(f"LOI generated for a {st} lead")
        except contracts.StateBlocked:
            pass
        except Exception as exc:                       # noqa: BLE001
            bad.append(f"LOI for {st} failed with {type(exc).__name__}, not StateBlocked")
        if pb.pick(w.session, "Monmouth", 15, key=f"audit-{st}", state=st):
            bad.append(f"partner_blast.pick accepted {st}")
        if pb.auto_spec(lead, "pof") is not None:
            bad.append(f"auto_spec built a note for a {st} lead")
        try:
            qp.costs_for(st)
            bad.append(f"quant_pricing.costs_for({st}) priced a blocked state")
        except ValueError:
            pass
    live = [p for p in sr._profiles().values() if p.live]
    thin = [p.code for p in live if not p.sources or not str(p.contract_type).strip()]
    if thin:
        bad.append(f"live profiles without sources or a contract type: {thin}")
    ev = (f"blocked {'/'.join(sr.blocked_states())}, supported {' '.join(sr.supported_states())}{order_note}; "
          f"{len(live)} live profiles all sourced; LOI / pick / auto_spec / verify_deal refuse {len(BLOCKED)} states")
    if bad:
        return FAIL, "; ".join(bad[:4]) + (f" (+{len(bad) - 4} more)" if len(bad) > 4 else "")
    return (WARN if order_note else PASS), ev


# =====================================================================================================================
# (f) JV buyout PDF accuracy
# =====================================================================================================================
MONEY = re.compile(r"\$\s?([\d]{1,3}(?:,\d{3})+|\d+)(?:\.\d{2})?")


def pdf_text(path: Path | str) -> str:
    from pypdf import PdfReader
    return " ".join(" ".join(p.extract_text() or "" for p in PdfReader(str(path)).pages).split())


def jv_amounts(text: str) -> list[int]:
    return [int(m.group(1).replace(",", "")) for m in MONEY.finditer(text)]


def _pdf_from_row(row: Any) -> str:
    import tempfile as _t
    for att in row.attachments_json or []:
        with _t.TemporaryDirectory(prefix="njw-jv-") as d:
            f = Path(d) / "a.pdf"
            f.write_bytes(base64.b64decode(att["b64"]))
            return pdf_text(f)
    return ""


def check_jv_pdf(w: World) -> tuple[str, str]:
    """For each fee tier the generated PDF prints exactly the fee, the contract price and the all-in, and all-in = contract
    + fee; a mismatched all-in is refused; the PDF a locked partner gets prints the locked fee, a new buyer the default."""
    from engine import contracts
    bad: list[str] = []
    n = 0
    with _patched_contracts(w.tmp):
        for fee in FEES:
            all_in = SELLER_PRICE + fee
            p = contracts.generate_partner_buyout_agreement_pdf("1 Audit St, Asbury Park", "Monmouth", "NJ", "Test Buyer",
                                                                "Test Buyer LLC", SELLER_PRICE, fee, all_in, out_dir=w.tmp / "jv")
            text = pdf_text(p)
            amounts = set(jv_amounts(text))
            n += 1
            for label, val in (("fee", fee), ("contract price", SELLER_PRICE), ("all-in", all_in)):
                if val not in amounts:
                    bad.append(f"{fee // 1000}K tier: {label} {val:,} not printed")
            extra = amounts - {fee, SELLER_PRICE, all_in}
            if extra:
                bad.append(f"{fee // 1000}K tier: unexpected amounts {sorted(extra)}")
            if SELLER_PRICE + fee != all_in:
                bad.append("inputs inconsistent")
            try:
                contracts.generate_partner_buyout_agreement_pdf("1 Audit St, Asbury Park", "Monmouth", "NJ", "Test Buyer", None,
                                                                SELLER_PRICE, fee, all_in + 1000, out_dir=w.tmp / "jv")
                bad.append(f"{fee // 1000}K tier: a wrong all-in was accepted")
            except ValueError:
                pass
        # the partner-specific PDFs: locked fee for the locked partner, the deal's default for a new buyer
        w.set_fees(20_000, {w.targets["locked"].email: 10_000})
        render_queue_paths(w)
        for key, want in (("locked", 10_000), ("jvnew", 20_000)):
            row = w.held.get(key)
            if row is None:
                bad.append(f"no JV hold for the {key} partner")
                continue
            text = _pdf_from_row(row)
            if not text:
                bad.append(f"{key}: no PDF attached")
                continue
            n += 1
            amounts = set(jv_amounts(text))
            if not {want, SELLER_PRICE, SELLER_PRICE + want} <= amounts:
                bad.append(f"{key} partner: PDF lacks fee {want:,} / contract {SELLER_PRICE:,} / all-in {SELLER_PRICE + want:,}")
            other = ({10_000, 20_000} - {want}) & amounts
            if other:
                bad.append(f"{key} partner: PDF also prints the other fee {sorted(other)}")
    ev = f"{n} PDFs read: tiers {'/'.join(str(f // 1000) + 'K' for f in FEES)}, locked partner 10K, new buyer 20K (default)"
    return (FAIL, "; ".join(bad[:4]) + " | " + ev) if bad else (PASS, ev)


# =====================================================================================================================
# (g) public-doc leak guard
# =====================================================================================================================
def _guard_regexes() -> tuple[re.Pattern[str], re.Pattern[str], re.Pattern[str]]:
    """The regexes of tests/test_pii_and_spread_guard.py when that module is importable (one definition), else a copy."""
    try:
        import importlib
        g = importlib.import_module("tests.test_pii_and_spread_guard")
        return g.MONEY, g.LADDER_WORDS, g.OFFER_WORDS
    except Exception:                                  # noqa: BLE001 - run from a checkout without tests/
        money = re.compile(r"\$\d{3},\d{3}")
        ladder = re.compile(r"(?i)\b(?:locked|default|stretch|tier|ladder|early[- ]bird)\b")
        offer = re.compile(r"(?i)\b(?:max(?:imum)?(?: seller)? offer|walk-?away|seller(?:'s)? floor|our ceiling|my ceiling|"
                           r"max seller offer)\b[^.\n]{0,40}?" + money.pattern)
        return money, ladder, offer


def tracked_public_files(root: Path = ROOT) -> list[str]:
    """Tracked or about-to-be-tracked (untracked, not ignored) files under docs/ and config/, plus CLAUDE.md."""
    r = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", "docs", "config", "CLAUDE.md"],
                       cwd=root, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("git ls-files failed: " + (r.stderr or "").strip()[:80])
    return [f for f in r.stdout.split("\n") if f and f.lower().endswith((".md", ".yaml", ".yml", ".txt", ".json", ".csv"))]


def scan_public_text(files: dict[str, str]) -> list[str]:
    money, ladder, offer = _guard_regexes()
    out: list[str] = []
    for name, text in files.items():
        for n, line in enumerate(text.splitlines(), 1):
            if ladder.search(line) and len(set(money.findall(line))) >= 2:
                out.append(f"{name}:{n} fee ladder")
            if offer.search(line):
                out.append(f"{name}:{n} max-offer / floor figure")
    return out


PRIVATE_PROBES = ("data/overnight_drops/.audit-probe", "output/.audit-probe")


def check_public_docs(root: Path = ROOT, files: dict[str, str] | None = None) -> tuple[str, str]:
    bad: list[str] = []
    try:
        names = tracked_public_files(root)
    except (OSError, RuntimeError) as exc:
        return WARN, f"cannot list tracked files ({type(exc).__name__}): {exc}"
    texts = files if files is not None else {n: (root / n).read_text(encoding="utf-8", errors="ignore")
                                            for n in names if (root / n).is_file()}
    bad += scan_public_text(texts)
    for probe in PRIVATE_PROBES:
        ign = subprocess.run(["git", "check-ignore", "-q", probe], cwd=root, capture_output=True)
        if ign.returncode != 0:
            bad.append(f"{probe.rsplit('/', 1)[0]}/ is not git-ignored")
    for folder in ("data/overnight_drops", "output"):
        tracked = subprocess.run(["git", "ls-files", "--", folder], cwd=root, capture_output=True, text=True).stdout.strip()
        if tracked:
            bad.append(f"{folder}/ has tracked files")
    ev = f"{len(texts)} public files scanned (docs, config, CLAUDE.md); data/overnight_drops/ and output/ ignored and untracked"
    return (FAIL, "; ".join(bad[:5]) + (f" (+{len(bad) - 5} more)" if len(bad) > 5 else "") + " | " + ev) if bad else (PASS, ev)


# =====================================================================================================================
# (h) sender pool no-op with one mailbox, (i) self-mail accounting
# =====================================================================================================================
def check_sender_pool(w: World) -> tuple[str, str]:
    """One mailbox configured: pool_active is false, pick_sender returns the primary and touches no state, record_send /
    record_bounce / on_error do nothing. Two mailboxes with no password set stay inactive too."""
    from core.config import settings
    from db.models import SwarmState
    from engine import sender_pool as sp
    bad: list[str] = []
    d = w.tmp / "pool"
    d.mkdir(exist_ok=True)
    one = d / "one.yaml"
    one.write_text("accounts:\n  - {id: primary, role: primary, daily_cap: 110}\n")
    two = d / "two.yaml"
    two.write_text("accounts:\n  - {id: primary, role: primary, daily_cap: 110}\n"
                   "  - {id: pool2, email: audit-two@example.test, password_env: AUDIT_POOL_PW_UNSET, daily_cap: 100, role: pool}\n")
    saved_file, saved_local = sp.SENDER_FILE, settings().get("sender_accounts")
    try:
        settings().pop("sender_accounts", None)
        with env_set(SMTP_USER="jordan@example.test", SMTP_APP_PASSWORD="abcdefghijklmnop", AUDIT_POOL_PW_UNSET=None):
            for label, path in (("one mailbox", one), ("two mailboxes, no password", two)):
                sp.SENDER_FILE = path
                accts = sp.load_accounts()
                if sp.pool_active(accts):
                    bad.append(f"{label}: pool_active is true")
                before = w.session.get(SwarmState, sp.STATE_KEY)
                acct = sp.pick_sender(w.session, "cold")
                if acct is None or acct.role != "primary":
                    bad.append(f"{label}: pick_sender did not return the primary")
                sp.record_send(w.session, "primary", "<a@audit>", to="x@example.test")
                sp.record_bounce(w.session, "x@example.test")
                after = w.session.get(SwarmState, sp.STATE_KEY)
                if (before is None) != (after is None) or (after is not None and before is not None
                                                           and after.value_json != before.value_json):
                    bad.append(f"{label}: pool state was written")
            sp.SENDER_FILE = saved_file
        shipped = [a for a in _shipped_accounts(saved_file)]
        if len(shipped) > 1:
            bad.append(f"the shipped config/sender_accounts.yaml lists {len(shipped)} mailboxes")
    finally:
        sp.SENDER_FILE = saved_file
        if saved_local is not None:
            settings()["sender_accounts"] = saved_local
    ev = "one primary mailbox: pool inactive, pick_sender -> primary, no pool state written (also with an unusable 2nd mailbox)"
    return (FAIL, "; ".join(bad)) if bad else (PASS, ev)


def _shipped_accounts(path: Path) -> list[Any]:
    import yaml
    try:
        data = yaml.safe_load(Path(path).read_text()) or {}
    except (OSError, yaml.YAMLError):
        return []
    return [a for a in (data.get("accounts") or []) if isinstance(a, dict)]


def check_internal_mail() -> tuple[str, str]:
    from engine import throughput as tp
    me = "jordan@example.test"
    bad: list[str] = []
    with env_set(SMTP_USER=me):
        cases = [
            ("FirmOutbox row, [njw-brief]", SimpleNamespace(to_email="pat@broker.example", subject="[njw-brief] 1 Audit St"), False),
            ("FirmOutbox row, Re: [njw-hold]", SimpleNamespace(to_email="pat@broker.example", subject="Re: [njw-hold] x"), False),
            ("FirmOutbox row, to the operator", SimpleNamespace(to_email=me.upper(), subject="Weekly sheet"), False),
            ("Interaction note, [njw-sms]", SimpleNamespace(notes="[njw-sms] draft", contact=None), False),
            ("dict, [njw-blast]", {"to": "x@y.example", "subject": "[njw-blast] preview"}, False),
            ("tuple, [njw-audit]", ("x@y.example", "[njw-audit] report"), False),
            ("partner note", SimpleNamespace(to_email="will@audit-buyers.example", subject="As-is deals"), True),
            ("opener", SimpleNamespace(to_email="pat@broker.example", subject="1 Audit St"), True),
        ]
        for label, row, want in cases:
            if tp.is_external_send(row) is not want:
                bad.append(f"{label}: is_external_send != {want}")
    return (FAIL, "; ".join(bad)) if bad else (PASS, f"{len(cases)} cases: [njw-...] subjects and the operator's own address are never external")


# =====================================================================================================================
# --db: the live offers of a real database, read-only
# =====================================================================================================================
class RealDeals:
    """Scans a real database's live offers (read-only) with the same renderers. Counts only: no street, name or price leaves."""

    def __init__(self, session: Any, limit: int = 40):
        self.session = session
        self.limit = limit

    def deals(self) -> list[Any]:
        from sqlalchemy import select

        from db.models import Lead
        return [ld for ld in self.session.scalars(select(Lead).where(Lead.offer_amount.is_not(None), Lead.offer_amount > 0)
                                                  .limit(self.limit))
                if ld.property is not None and ld.property.current_valuation is not None]

    def _texts(self, lead: Any) -> tuple[dict[str, str], int]:
        from db.models import FirmTarget
        from engine import firm_outbox as fo
        from engine import partner_blast as pb
        out: dict[str, str] = {}
        skipped = 0
        spec = None
        try:
            spec = pb.auto_spec(lead, "pof")
        except Exception:                              # noqa: BLE001
            skipped += 1
        if spec:
            out["teaser"] = "\n".join([spec["subject"], spec["buyer_body"], spec["agent_body"], spec["summary"]])
        p = lead.property
        t = FirmTarget(kind="flipper", stream="s1", email="audit-transient@example.test", name="Audit Partner",
                       county=p.county, stage="CONTACTED", data_json={"nda_signed": 1, "state": "NJ"})   # never added to the session
        try:
            memo = fo.waterfall_memo(self.session, t, lead_ids={lead.id})
        except Exception:                              # noqa: BLE001
            memo, skipped = None, skipped + 1
        if memo:
            out["memo"] = memo
        return out, skipped

    def scan_leaks(self) -> tuple[int, int, list[str], int]:
        leaks: list[str] = []
        n_texts = skipped = 0
        deals = self.deals()
        for i, lead in enumerate(deals):
            texts, sk = self._texts(lead)
            skipped += sk
            price = float(lead.offer_amount)
            for label, text in texts.items():
                n_texts += 1
                hit = find_amount(text, price)
                if hit:
                    leaks.append(f"deal #{i}: seller price in {label}")
        return len(deals), n_texts, leaks, skipped

    def scan_attendance(self) -> tuple[int, int, list[str], int]:
        hits: list[str] = []
        n_texts = skipped = 0
        deals = self.deals()
        for i, lead in enumerate(deals):
            texts, sk = self._texts(lead)
            skipped += sk
            for label, text in texts.items():
                n_texts += 1
                if attendance_hits(text):
                    hits.append(f"deal #{i}: attendance wording in {label}")
        return len(deals), n_texts, hits, skipped


# =====================================================================================================================
# the runner
# =====================================================================================================================
# -- (j) v6.6: every automated send path consults the person's one conversation memory ------------------------------------------------
CONVO_SEND_CALLS = ("send_smtp", "send_sms")
CONVO_GATE_CALLS = {"may_send", "gate_item", "touch2_block", "check_reply"}
CONVO_GATES = {                          # entrypoint -> the conversation call it must make (directly)
    "scripts/national_autopilot.py::send_item": "gate_item",
    "scripts/national_autopilot.py::refusal": "gate_item",
    "scripts/national_autopilot.py::pick_touch2": "gate_item",
    "scripts/national_autopilot.py::touch2_skip_reason": "touch2_block",
    "scripts/national_autopilot.py::pick_warm_followup": "gate_item",
    "engine/followup_scheduler.py::next_item": "gate_item",
    "engine/auto_negotiator.py::check_reply": "may_send",
    "engine/auto_negotiator.py::send_reply": "check_reply",
    "engine/sms_gateway.py::reserve_outbound": "may_send",
    "engine/desk_dispatch.py::dispatch": "may_send",
    "engine/offer_letter.py::dispatch": "may_send",
    "engine/buyer_relationships.py::dispatch_one": "may_send",
    "scripts/national_autopilot.py::send_agent_network_checkins": "may_send",
}
CONVO_SEND_SITES = {                     # a function that puts mail / a text on the wire -> the gated entrypoint in front of it
    "engine/auto_negotiator.py::send": "engine/auto_negotiator.py::send_reply",
    "engine/desk_dispatch.py::dispatch": "engine/desk_dispatch.py::dispatch",
    "engine/offer_letter.py::dispatch": "engine/offer_letter.py::dispatch",
    "engine/buyer_relationships.py::dispatch_one": "engine/buyer_relationships.py::dispatch_one",
    "engine/sms_gateway.py::send_sms": "engine/sms_gateway.py::reserve_outbound",
    "engine/sms_gateway.py::send_text": "engine/sms_gateway.py::reserve_outbound",
    "engine/sms_gateway.py::process_due_outbox": "engine/sms_gateway.py::reserve_outbound",
    "engine/sms_transport.py::_dispatch_program": "engine/sms_gateway.py::reserve_outbound",
    "engine/sms_transport.py::send_program_text": "engine/sms_gateway.py::reserve_outbound",
    "engine/sms_transport.py::send_reply": "engine/sms_gateway.py::reserve_outbound",
    "scripts/national_autopilot.py::send_item": "scripts/national_autopilot.py::send_item",
    "scripts/national_autopilot.py::tick_warm_followups": "scripts/national_autopilot.py::pick_warm_followup",
    "scripts/national_autopilot.py::send_agent_network_checkins": "scripts/national_autopilot.py::send_agent_network_checkins",
}
CONVO_EXEMPT = {                         # not a counterparty conversation, or a human click
    "engine/desk_alerts.py::emit": "operator self-mail",
    "scripts/national_autopilot.py::mail_self": "operator self-mail",
    "engine/sms_transport.py::send_operator_text": "a text to the operator",
    "engine/sms_negotiator.py::deliver": "operator alert",
    "engine/sms_negotiator.py::_packet": "materials the buyer asked for by text (after the non-circumvention unlock)",
    "engine/money_safety.py::_smtp_send": "the contractual cancellation / EMD refund notice (owed, never optional)",
    "engine/autopilot.py::send": "retired NJ cockpit, a human click",
    "web/app.py::agent_send": "retired NJ cockpit, a human click",
}


def check_conversation_gate(read: Callable[[str], str] | None = None, files: list[str] | None = None) -> tuple[str, str]:
    """Static: every function that calls send_smtp / send_sms is mapped to a gated entrypoint (or exempt with a reason), and every gated
    entrypoint still calls its conversation gate. FAIL names a new, unmapped send site or a lost gate."""
    read = read or _read_source
    files = files if files is not None else _py_files(read)
    fails: list[str] = []
    for ref, gate in CONVO_GATES.items():
        names, why = _body_calls(read, ref)
        if names is None:
            fails.append(why)
        elif gate not in names:
            fails.append(f"{ref} no longer calls conversation {gate}")
    for rel in files:
        if rel.startswith("tests/") or rel == "scripts/pipeline_health_audit.py":
            continue
        try:
            tree = ast.parse(read(rel), filename=rel)
        except (OSError, SyntaxError):
            continue
        for fn in sorted(_functions_with_calls(tree, CONVO_SEND_CALLS)):
            ref = f"{rel}::{fn}"
            if ref in CONVO_EXEMPT:
                continue
            if ref not in CONVO_SEND_SITES:
                fails.append(f"send site without conversation.may_send: {ref}")
            elif CONVO_SEND_SITES[ref] not in CONVO_GATES:
                fails.append(f"{ref} maps to an ungated entrypoint {CONVO_SEND_SITES[ref]}")
    if fails:
        return FAIL, "; ".join(fails[:4]) + (f" (+{len(fails) - 4} more)" if len(fails) > 4 else "")
    return PASS, f"{len(CONVO_SEND_SITES)} send sites behind {len(CONVO_GATES)} conversation gates; {len(CONVO_EXEMPT)} exempt (self-mail / human / owed notice)"


CHECKS: dict[str, tuple[str, str, bool]] = {
    # id: (letter, title, needs the world)
    "caps": ("a", "daily-cap reachability (110 clean external e-mails)", False),
    "can_contact": ("b", "can_contact coverage of every send entrypoint", False),
    "seller_leak": ("c", "no seller price / fee in buyer copy", True),
    "attendance": ("d", "no physical-walkthrough phrasing", True),
    "states": ("e", "blocked / unverified states refused", True),
    "jv_pdf": ("f", "JV buyout PDF partner-fee accuracy", True),
    "public_docs": ("g", "public-doc leak guard + private folders ignored", False),
    "sender_pool": ("h", "sender pool is a no-op with one mailbox", True),
    "internal_mail": ("i", "self-mails excluded from the external count", False),
    "conversation": ("j", "every automated send consults the person's conversation (v6.6)", False),
}


def resolve_only(only: list[str] | None) -> list[str]:
    if not only:
        return list(CHECKS)
    letters = {v[0]: k for k, v in CHECKS.items()}
    out: list[str] = []
    for raw in only:
        key = raw.strip().lower()
        key = letters.get(key, key)
        if key not in CHECKS:
            raise ValueError(f"unknown check {raw!r}; choose from {', '.join(f'{v[0]}={k}' for k, v in CHECKS.items())}")
        if key not in out:
            out.append(key)
    return out


@contextlib.contextmanager
def open_world() -> Iterator[World]:
    """Fresh rules, an invented operator, a temp database holding the invented world. The temp folder is removed on exit."""
    tmp = Path(tempfile.mkdtemp(prefix="njw-audit-"))
    try:
        with live_rules(), operator_identity(), quiet_logs(), _patched_contracts(tmp):
            with database_at(f"sqlite:///{tmp / 'audit.db'}") as session:
                world = build_world(session, tmp)
                session.commit()
                yield world
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run(only: list[str] | None = None, real_db: Path | None = None, world: World | None = None) -> list[Result]:
    """Run the selected checks and return their results. `world` lets a caller (the tests) reuse one built world."""
    keys = resolve_only(only)
    results: list[Result] = []

    def one(key: str, fn: Callable[[], tuple[str, str]]) -> None:
        letter, title, _ = CHECKS[key]
        try:
            status, ev = fn()
        except Exception as exc:                       # noqa: BLE001 - a crashed check is a failed check
            status, ev = FAIL, f"check crashed: {type(exc).__name__}: {' '.join(str(exc).split())[:160]}"
            if world is not None:
                world.session.rollback()               # one crashed check must not poison the next
        results.append(Result(key, f"({letter}) {title}", status, ev))

    need_world = any(CHECKS[k][2] for k in keys)
    with contextlib.ExitStack() as stack:
        stack.enter_context(live_rules())
        stack.enter_context(quiet_logs())
        stack.enter_context(operator_identity())
        real: RealDeals | None = None
        if need_world:
            w = world or stack.enter_context(open_world())
            stack.enter_context(engine_active(w))
            stack.enter_context(_patched_contracts(w.tmp))
            world = w
        if real_db is not None and any(k in keys for k in ("seller_leak", "attendance")):
            real = stack.enter_context(readonly_deals(real_db))
        table: dict[str, Callable[[], tuple[str, str]]] = {
            "caps": check_caps,
            "can_contact": check_can_contact,
            "seller_leak": lambda: check_seller_leak(world, real),
            "attendance": lambda: check_attendance(world, real),
            "states": lambda: check_states(world),
            "jv_pdf": lambda: check_jv_pdf(world),
            "public_docs": check_public_docs,
            "sender_pool": lambda: check_sender_pool(world),
            "internal_mail": check_internal_mail,
            "conversation": check_conversation_gate,
        }
        for key in keys:
            one(key, table[key])
    return results


def render_table(results: list[Result]) -> str:
    w1 = max(len(r.title) for r in results)
    lines = [f"{'check'.ljust(w1)}  status  evidence", f"{'-' * w1}  ------  --------"]
    for r in results:
        lines.append(f"{r.title.ljust(w1)}  {r.status.ljust(6)}  {r.evidence}")
    n = {s: sum(1 for r in results if r.status == s) for s in (PASS, WARN, FAIL)}
    lines.append("")
    lines.append(f"{n[PASS]} PASS, {n[WARN]} WARN, {n[FAIL]} FAIL")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--only", default="", help="comma-separated check ids or letters, e.g. caps,c,states")
    ap.add_argument("--db", default="", help="also scan this database's live offers for (c) and (d), read-only")
    args = ap.parse_args(argv)
    try:
        only = resolve_only([x for x in args.only.split(",") if x.strip()]) if args.only else None
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    # The audit needs no secret: never load the operator's .env (SMTP app password) into this process.
    os.environ.setdefault("WHOLESALING_ENV_FILE", str(Path(tempfile.gettempdir()) / "njw-audit-no-env-file"))
    real_db = Path(args.db).expanduser().resolve() if args.db else None
    if real_db is not None and not real_db.is_file():
        print(f"error: --db {args.db}: no such file", file=sys.stderr)
        return 2
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        results = run(only, real_db)
    if args.json:
        print(json.dumps({"results": [r.as_dict() for r in results],
                          "summary": {s: sum(1 for r in results if r.status == s) for s in (PASS, WARN, FAIL)}}, indent=2))
    else:
        print(render_table(results))
    return 1 if any(r.status == FAIL for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
