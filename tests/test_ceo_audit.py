"""The forensic audit (2026-11-14): outcomes per house the desk e-mailed, rates by offer-to-ask band and house kind,
firm-stream sends against replies, and the threads where the agent wrote last."""
from __future__ import annotations

from datetime import datetime, timedelta

from db.models import ContactType, FirmOutbox, FirmReply, InboundReply, Interaction, utcnow
from engine import ceo_audit as ca
from tests.factories import add_contact, make_lead
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_gmail_autopilot import live  # noqa: F401 - pytest fixture


def _lead(db, *, units=1, ask=500000, offer=None, intents=(), counter=None, outcome=None, hours_ago=30, text=None,
          status="sent"):
    ld = make_lead(db, sheriff_days=None, stale_listing=True, list_price=ask, dwellings=units,
                   listing_text=text or "Sold as-is, needs work.")
    if offer:
        ld.offer_amount = offer
    add_contact(db, ld, contact_type=ContactType.LISTING_AGENT, name="Pat Agent", phone=None,
                email=f"pat{ld.id}@broker.example")
    from engine.gmail_autopilot import now_eastern                 # interactions are stored in naive Eastern time
    db.add(Interaction(lead_id=ld.id, channel="email", outcome=outcome or "OFFER_SENT_TO_AGENT",
                       occurred_at=now_eastern() - timedelta(hours=hours_ago + 2)))
    if intents or counter:
        db.add(InboundReply(message_id=f"<r{ld.id}@b>", lead_id=ld.id, from_email=f"pat{ld.id}@broker.example",
                            status=status, intents_json=list(intents), counter_amount=counter,
                            created_at=utcnow() - timedelta(hours=hours_ago)))
    db.flush()
    return ld


def test_outcomes_and_rates_by_band_units_and_tenants(live):
    db = live
    won = _lead(db, units=2, ask=535000, offer=470000, intents=("ACCEPT",), text="Tenant occupied 2-family, as-is.")
    warm = _lead(db, units=2, ask=625000, offer=515000, intents=("POF_REQUEST",))
    dead = _lead(db, ask=600000, offer=390000, intents=("REJECT",))
    far = _lead(db, ask=500000, offer=320000, intents=("COUNTER",), counter=480000)
    silent = _lead(db, ask=450000, offer=None, outcome="AGENT_OPENER_SENT")
    db.commit()
    rows = {r.lead_id: r for r in ca.lead_rows(db)}
    assert rows[won.id].outcome == "accepted" and rows[won.id].tenants and rows[won.id].ratio == 0.879
    assert rows[warm.id].outcome == "warm" and "POF_REQUEST" in rows[warm.id].why
    assert rows[dead.id].outcome == "dead" and rows[far.id].outcome == "dead"
    assert rows[silent.id].outcome == "silent" and rows[silent.id].openers == 1
    bands = {g: (n, pos) for g, n, _, pos, _ in ca.rates(list(rows.values()), lambda r: ca._band(r.ratio))}
    assert bands["85-90%"] == (1, 100.0) and bands["80-85%"] == (1, 100.0) and bands["<65%"][1] == 0


def test_the_report_names_houses_but_the_log_counts_only(live):
    db = live
    _lead(db, units=2, ask=535000, offer=470000, intents=("ACCEPT",))
    _lead(db, ask=500000, offer=440000, intents=("AVAILABLE",), hours_ago=20)           # both wrote last: dropped
    db.add(FirmOutbox(key="p1", stream="s6", kind="pitch", to_email="a@law.example", subject="s", body="b",
                      status="sent", sent_at=utcnow()))
    db.add(FirmOutbox(key="p2", stream="s1", kind="partner_note", to_email="k@cb.example", subject="s", body="b",
                      status="sent", sent_at=utcnow()))
    db.add(FirmReply(message_id="<k>", stream="s1", from_email="k@cb.example", intent="interested"))
    db.commit()
    text, counts = ca.build(db, utcnow())
    assert "Test St" in text and "[accepted]" in text and "Dropped threads" in text
    assert "s6   pitch" in text and "s1   partner_note" in text
    assert counts["audit_leads"] == 2 and counts["audit_warm"] == 1 and counts["audit_dropped"] == 2
    assert all(isinstance(v, int) for v in counts.values())


def test_the_desk_task_mails_the_report_and_logs_counts(db, tmp_path, monkeypatch):
    """2026-11-14: the first live run died on a missing import in the task path; this runs the task itself."""
    from engine import cloud_desk as cd
    _lead(db, units=2, ask=535000, offer=470000, intents=("ACCEPT",))
    db.commit()
    sent = []
    monkeypatch.setenv("SMTP_USER", "jordan@example.test")
    monkeypatch.setenv("SMTP_APP_PASSWORD", "p")
    monkeypatch.setattr(cd, "_send_self_files", lambda *a, **k: sent.append(a[2]))
    kw = dict(now=datetime(2026, 11, 14, 7, 0), smtp_factory=None, user="jordan@example.test", pw="p",
              desk_key="x" * 40, root=tmp_path)
    out = cd._work("audit", approve_id=None, **kw)
    assert "audit_error" not in out and out["audit_leads"] == 1 and out["audit_mailed"] == 1
    assert sent and sent[0].startswith("[njw-audit] ")


def test_a_reply_answered_an_hour_later_is_not_dropped_and_another_buyers_accept_is_dead(live):
    """Our sends are stored in Eastern time, replies in UTC: a 9:00 ET reply answered at 10:00 ET is answered."""
    db = live
    ld = _lead(db, ask=500000, offer=440000, intents=("AVAILABLE",), hours_ago=30)
    reply = db.query(InboundReply).filter_by(lead_id=ld.id).one()
    from engine.gmail_autopilot import now_eastern
    from datetime import timezone
    sent_e = now_eastern(reply.created_at.replace(tzinfo=timezone.utc)) + timedelta(hours=1)
    db.add(Interaction(lead_id=ld.id, channel="email_smtp", outcome="AGENT_FOLLOWUP_SENT", occurred_at=sent_e))
    other = _lead(db, ask=737000, offer=486600, intents=("ACCEPT", "UNDER_CONTRACT"))
    db.commit()
    rows = {r.lead_id: r for r in ca.lead_rows(db)}
    assert ca.dropped(db, list(rows.values()), utcnow()) == []
    assert rows[other.id].outcome == "dead"


def test_a_thread_closed_by_a_no_or_a_thank_you_is_not_dropped(live):
    """2026-11-14 audit: "no, this will not work", "Thank you" and "Feel free" (dismissed by the desk or a note) were
    listed as dropped threads; only a reply still owed an answer is."""
    db = live
    thanks = _lead(db, ask=449900, offer=282900, intents=("AVAILABLE", "COUNTER"), status="dismissed")
    no = _lead(db, ask=739000, offer=532100, intents=("AVAILABLE", "REJECT"))
    owed = _lead(db, ask=500000, offer=440000, intents=("AVAILABLE",))
    db.commit()
    rows = ca.lead_rows(db)
    out = ca.dropped(db, rows, utcnow())
    assert len(out) == 1 and out[0].startswith(f"#{owed.id} ")
    assert {r.lead_id for r in rows if r.settled} == {thanks.id, no.id}


def test_a_note_records_an_offer_saves_facts_then_mails_the_brief(db, tmp_path, monkeypatch):
    """2026-11-14: 63 Fixture Ave's $390,000 recorded as the offer on the table; 4 Placeholder Ter's 1,784 sq ft saved and
    re-valued before its brief goes out; a true close_replies no longer crashes after a sent reply."""
    from engine import cloud_desk as cd
    from engine import offer_math as om
    heck = _lead(db, ask=450000, offer=None, intents=("AVAILABLE",))
    rich = _lead(db, ask=495000, offer=None, intents=("ASKS_SHOWING",))
    db.commit()
    monkeypatch.setenv("SMTP_USER", "jordan@example.test")
    monkeypatch.setenv("SMTP_APP_PASSWORD", "p")
    sent = []
    monkeypatch.setattr(cd, "_send_self_files", lambda *a, **k: sent.append((a[2], a[3])))
    monkeypatch.setattr(om, "firm_up", lambda s, lead, **k: om.FirmOffer(tier="firm", offer=420000, final=425000))
    hs, rs = heck.property.street_address, rich.property.street_address
    key = "k" * 32
    note = cd.seal_note([{"street": hs, "offer_on_table": "390,000", "notes": "seller wants a walkthrough",
                          "followup_at": "2026-11-16T09:30:00", "close_replies": True},
                         {"brief": rs}, {"street": rs, "sqft": 1784, "beds": 4, "baths": 2.5}], cd.public_hex(key))
    out = cd.apply_note(note, key)
    assert out["note_done"] == 3 and out["briefs_mailed"] == 1 and "note_errors" not in out, out
    db.expire_all()
    assert heck.offer_amount == 390000 and heck.status_stage == "NEGOTIATING" and "walkthrough" in heck.notes
    assert rich.property.sqft == 1784 and sent and sent[0][0].startswith("[njw-brief] ")
    assert "1784 sq ft" in sent[0][1]                                     # the brief ran after the facts were saved


def test_a_brief_shows_repairs_rents_and_a_rehabbers_profit_at_each_price(live):
    """2026-11-14, the call with a co-buyer: every number on one page, including what a flipper clears at our price."""
    db = live
    ld = _lead(db, ask=559000, offer=470000, intents=("ACCEPT",),
               text="Tenant occupied, rents $2,400/mo, sold as-is, needs work.")
    v = ld.property.current_valuation
    assert v is not None and v.arv_estimate
    db.commit()
    text = ca.brief(db, ld, prices=[470000, 445000])
    assert "repairs $" in text and "$2,400/mo" in text
    assert "a rehabber paying $470,000: profit" in text and "a rehabber paying $445,000: profit" in text
