"""v6.6: buyer_shortlist ranks verified cash buyers (recorded purchases, a buy box they stated, a reply to us) above agents and
brokerages that only match on ZIP; a realty / realtygroup / realtors domain or an agent role costs points unless tagged as a buyer.
Invented buyers and streets only."""
from __future__ import annotations

from datetime import datetime, timezone

from engine import buyer_shortlist as bs

NOW = datetime(2026, 12, 10, 15, tzinfo=timezone.utc)
DEAL = {"id": "d1", "street": "14 Example St", "city": "Columbus", "state": "OH", "zip": "43205", "market": "Columbus, OH",
        "stage": "FLOOR_CONFIRMED", "buyers": {}}


def _row(email, **over):
    row = {"id": email, "email": email, "email_verdict": "SAFE_TO_EMAIL", "state": "OH", "zips": ["43205"]}
    row.update(over)
    return row


def test_a_realty_domain_that_only_matches_on_zip_ranks_below_a_verified_cash_buyer():
    agent = _row("pat@examplerealtygroup.com", role="Listing agent", replied_before=False)
    cash = _row("ops@example-holdings.com", purchases=4, last_purchase="2026-10-01")
    stated = _row("lee@example-capital.com", buy_box_received_at="2026-12-01T10:00:00+00:00")
    replied = _row("sam@example-homes-llc.com", replied_before=True)
    ranked = bs.rank(DEAL, [agent, cash, stated, replied], NOW)
    ids = [r["id"] for r in ranked]
    assert ids[-1] == agent["id"]                                         # still shortlisted, but last
    assert set(ids[:3]) == {cash["id"], stated["id"], replied["id"]}
    assert all(r["verified"] for r in ranked[:3])


def test_the_brokerage_penalty_and_the_verified_bonus_are_explained():
    pts_agent, why_agent = bs.score(_row("pat@examplerealty.com"), DEAL, NOW)
    assert any("brokerage / agent contact" in r for r in why_agent)
    pts_cash, why_cash = bs.score(_row("ops@example-holdings.com", purchases=3), DEAL, NOW)
    assert any(r.startswith("verified cash buyer: 3 recorded purchases") for r in why_cash)
    assert pts_cash > pts_agent


def test_a_realty_domain_tagged_as_a_buyer_has_no_penalty():
    tagged = _row("pat@examplerealty.com", tags=["cash_buyer"])
    assert bs.tagged_buyer(tagged)
    _, why = bs.score(tagged, DEAL, NOW)
    assert not any("brokerage" in r for r in why)
    assert bs.tagged_buyer(_row("x@y.com", role="Cash buyer")) and not bs.tagged_buyer(_row("x@y.com", role="Investor agent / buyer"))


def test_brokerage_detection_reads_domain_name_and_role_not_ordinary_llcs():
    assert bs.brokerage_like(_row("a@realtygroupexample.com"))
    assert bs.brokerage_like(_row("a@gmail.com", name="Example Realty"))
    assert bs.brokerage_like(_row("a@gmail.com", role="Realtor"))
    assert not bs.brokerage_like(_row("a@example-holdings.com", name="Example Holdings LLC"))


def test_a_scout_researched_box_is_not_a_stated_buy_box():
    assert bs.buyer_evidence(_row("a@b.com", box="Detroit east side SFH, 48205")) == []
    assert bs.buyer_evidence(_row("a@b.com", box_source="buyer")) == ["a stated buy box"]


def test_verified_buyer_outranks_a_higher_scoring_unverified_one():
    # the unverified one has price, product and rehab fit; the verified one only the ZIP and a reply
    rich = _row("x@example-funds.com", price_min=50000, max_price=300000, box="single family rehab")
    deal = {**DEAL, "buyer_price": 120000, "property_type": "single family", "rehab": "medium rehab"}
    verified = _row("v@example-holdings.com", replied_before=True)
    ranked = bs.rank(deal, [rich, verified], NOW)
    assert [r["id"] for r in ranked] == [verified["id"], rich["id"]]
