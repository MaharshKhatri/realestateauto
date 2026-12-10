"""v6.2 step 3e: a contact who is the listing agent on any active deal never gets a buyer, partner or JV note (metro blast / acceptance blast,
partner_blast.pick, firm_outbox.enqueue, the national sender's partner track). Invented names and addresses."""
from __future__ import annotations

import pytest

from engine import listing_agents


@pytest.fixture()
def agents(monkeypatch):
    from engine import deal_ledger
    monkeypatch.setattr(deal_ledger, "doc", lambda: {"deals": {
        "a": {"stage": "NEGOTIATING", "agent_email": "Pat@Brokerage.example.com", "agent_phone": "(555) 010-1234"},
        "b": {"stage": "DEAD", "agent_email": "gone@brokerage.example.com"}}})
    from engine import auto_negotiator
    na = auto_negotiator._na()
    monkeypatch.setattr(na, "load_queue", lambda: [{"to": "queued@agency.example.com", "track": "deal"},
                                                   {"to": "buyer@fund.example.com", "track": "partner"}])
    listing_agents.reset()
    yield
    listing_agents.reset()


def test_who_counts_as_an_active_listing_agent(agents):
    assert listing_agents.is_listing_agent("pat@brokerage.example.com")
    assert listing_agents.is_listing_agent("555-010-1234")
    assert listing_agents.is_listing_agent("queued@agency.example.com")
    assert not listing_agents.is_listing_agent("gone@brokerage.example.com")          # a dead deal's agent
    assert not listing_agents.is_listing_agent("buyer@fund.example.com")              # a partner-track recipient
    assert not listing_agents.is_listing_agent("")


def test_the_national_sender_refuses_a_partner_note_to_a_listing_agent(agents):
    import inspect
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import national_autopilot as na
    src = inspect.getsource(na.refusal)
    assert "listing_agents.is_listing_agent(to)" in src and "if partner:" in src


def test_every_picker_reads_the_same_list():
    import inspect

    from engine import anthropic_dispo_brain, firm_outbox, partner_blast
    assert "listing_agents.contacts()" in inspect.getsource(partner_blast.blocked)
    assert "listing_agents.is_listing_agent(ob.to)" in inspect.getsource(firm_outbox.enqueue)
    assert "listing_agents.is_listing_agent" in inspect.getsource(firm_outbox.deal_match)
    assert "listing_agents.is_listing_agent(email)" in inspect.getsource(anthropic_dispo_brain._matched_buyers)
    for sender in (anthropic_dispo_brain.dispatch_metro_buyer_blast, anthropic_dispo_brain.reply_teaser):   # v6.2c-2: one shared matcher
        assert "_matched_buyers(" in inspect.getsource(sender)


def test_the_partner_track_refusal_is_live(agents, tmp_path, monkeypatch):
    import sys
    from datetime import datetime, timezone
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import national_autopilot as na
    ctx = na.Context.__new__(na.Context) if hasattr(na, "Context") else None
    item = {"id": "P1", "to": "pat@brokerage.example.com", "track": "partner", "state": "OH", "street": ""}
    if ctx is None:
        pytest.skip("no Context")
    for attr, val in (("st", {}), ("dnc", set()), ("bounced", set()), ("emails", set())):
        setattr(ctx, attr, val)
    ctx.unconfirmed = lambda item: False
    ctx.street_seen = lambda item: False
    ctx.company_seen = lambda item: False
    monkeypatch.setattr(na, "state_rules", lambda: type("R", (), {"blocked": set()})())
    got = na.refusal(item, ctx, datetime(2026, 12, 9, 15, tzinfo=timezone.utc))
    assert got == ("permanent", "listing agent on an active deal: no partner or buyer note")
