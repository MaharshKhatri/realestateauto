"""2026-12-12: a Telnyx line-type lookup before the first text to a number; landlines skipped and stopped; daily cost counted."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from engine import carrier_lookup, sms_transport

NOW = datetime(2026, 12, 12, 15, 0, tzinfo=timezone.utc)


class Ledger:
    def __init__(self, sent=(), texted=False):
        self.sent, self.texted, self.stopped = set(sent), texted, []

    def suppress(self, phone, *, reason, source, now=None):
        self.stopped.append((phone, reason))

    def _db(self):
        ledger = self

        class Con:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, args):
                if "FROM inbound" in sql:
                    return SimpleNamespace(fetchone=lambda: (1,) if ledger.texted else None)
                hit = any(a in ledger.sent for a in args)
                return SimpleNamespace(fetchone=lambda: (1,) if hit else None)
        return Con()


@pytest.fixture
def lookup(monkeypatch, tmp_path):
    calls = []
    answers = {}

    def fake(number):
        calls.append(number)
        if answers.get(number) == "boom":
            raise OSError("down")
        return answers.get(number, "mobile"), "Carrier"
    monkeypatch.setenv("SMS_CARRIER_LOOKUP", "on")
    monkeypatch.setattr(carrier_lookup, "FETCH", fake)
    return SimpleNamespace(calls=calls, answers=answers, dir=tmp_path)


def gw(tmp_path, **kw):
    return SimpleNamespace(ledger=Ledger(**kw), config=SimpleNamespace(state_dir=str(tmp_path)))


def test_a_landline_first_text_is_skipped_and_stopped(lookup):
    lookup.answers["+15135550100"] = "fixed line"
    g = gw(lookup.dir)
    assert sms_transport.landline_first_text(g, "5135550100", NOW) is True
    assert g.ledger.stopped == [("5135550100", "carrier lookup: landline")]


def test_mobile_sends(lookup):
    g = gw(lookup.dir)
    assert sms_transport.landline_first_text(g, "5135550100", NOW) is False
    assert g.ledger.stopped == []


def test_no_lookup_for_a_number_we_texted_or_that_texted_us(lookup):
    assert sms_transport.landline_first_text(gw(lookup.dir, sent={"+15135550100"}), "5135550100", NOW) is False
    assert sms_transport.landline_first_text(gw(lookup.dir, texted=True), "5135550102", NOW) is False
    assert lookup.calls == []


def test_one_paid_lookup_per_number_then_cache(lookup):
    g = gw(lookup.dir)
    for _ in range(3):
        sms_transport.landline_first_text(g, "5135550100", NOW)
    assert lookup.calls == ["+15135550100"]


def test_a_failed_lookup_fails_open_and_is_counted(lookup):
    lookup.answers["+15135550100"] = "boom"
    g = gw(lookup.dir)
    assert sms_transport.landline_first_text(g, "5135550100", NOW) is False
    rep = carrier_lookup.report(state_dir=lookup.dir, now=NOW)
    assert rep["lookups"] == 1 and rep["failed"] == 1


def test_daily_report_counts_cost(lookup, monkeypatch):
    monkeypatch.setenv("TELNYX_LOOKUP_PRICE_USD", "0.005")
    lookup.answers["+15135550103"] = "fixed line"
    g = gw(lookup.dir)
    for n in ("5135550100", "5135550101", "5135550103"):
        sms_transport.landline_first_text(g, n, NOW)
    rep = carrier_lookup.report(state_dir=lookup.dir, now=NOW)
    assert rep["lookups"] == 3 and rep["skipped"] == 1 and rep["cost_usd"] == 0.015


def test_daily_cap_stops_lookups(lookup, monkeypatch):
    monkeypatch.setenv("SMS_LOOKUP_DAILY_CAP", "1")
    g = gw(lookup.dir)
    sms_transport.landline_first_text(g, "5135550100", NOW)
    sms_transport.landline_first_text(g, "5135550101", NOW)
    assert lookup.calls == ["+15135550100"]


def test_switch_off_means_no_lookup(lookup, monkeypatch):
    monkeypatch.setenv("SMS_CARRIER_LOOKUP", "off")
    assert sms_transport.landline_first_text(gw(lookup.dir), "5135550100", NOW) is False
    assert lookup.calls == []


def test_voip_is_skipped_on_the_mobile_only_profile_but_never_stopped(lookup):
    """v7.3: the Telnyx profile is mobile-only, so a VoIP first text is refused with 40021 anyway: skip it, keep the number reachable."""
    lookup.answers["+15135550104"] = "voip"
    lookup.answers["+15135550105"] = "toll free"
    g = gw(lookup.dir)
    assert sms_transport.landline_first_text(g, "5135550104", NOW) is True
    assert sms_transport.landline_first_text(g, "5135550105", NOW) is True
    assert g.ledger.stopped == []                                     # not on the stop list: they may still text us first


def test_voip_that_texted_us_is_never_screened(lookup):
    lookup.answers["+15135550104"] = "voip"
    assert sms_transport.landline_first_text(gw(lookup.dir, texted=True), "5135550104", NOW) is False
    assert lookup.calls == []


def test_unknown_line_type_is_sent(lookup):
    lookup.answers["+15135550106"] = "boom"
    assert sms_transport.landline_first_text(gw(lookup.dir), "5135550106", NOW) is False


def test_voip_is_texted_when_mobile_only_is_off_and_skippable_by_setting(lookup, monkeypatch):
    monkeypatch.setenv("SMS_MOBILE_ONLY", "off")
    lookup.answers["+15135550104"] = "voip"
    assert sms_transport.landline_first_text(gw(lookup.dir), "5135550104", NOW) is False
    monkeypatch.setenv("SMS_LOOKUP_SKIP_TYPES", "fixed line,voip")
    assert sms_transport.landline_first_text(gw(lookup.dir), "5135550104", NOW) is True


# -- 2026-12-12: "So you are not the buyer?" is answered, never the seller-net fallback; Michigan walker wording ---------------------
from engine import text_rules, walkthrough_policy  # noqa: E402


@pytest.mark.parametrize("q", ["So you are not the buyer?", "Are you the buyer?", "Who is buying it?", "who's the actual buyer",
                               "Are you buying it yourself?", "you're not the buyer?"])
def test_identity_questions_get_a_direct_answer(q):
    lines = text_rules.direct_answers(q)
    assert lines and lines[0].startswith("Yes, I'm the buyer:") and "Khatri" in lines[0]
    fallback = text_rules.fallback_texts({"state": "IN"}, q)
    assert fallback and all("net" not in t for t in fallback)
    assert text_rules.suggestion({}, q).startswith("Yes, I'm the buyer")


def test_ordinary_buyer_mentions_are_not_identity_questions():
    for q in ("buyer to pay title fees", "I have a buyer", "what is the buyer paying"):
        assert not text_rules.IDENTITY_Q.search(q)


def test_michigan_walker_is_the_local_investment_partner():
    mi, oh = {"state": "MI"}, {"state": "OH"}
    assert walkthrough_policy.walker(mi) == "my local investment partner"
    line = walkthrough_policy.line(mi, has_buyer=True, photos_online=False)
    assert "my local investment partner" in line and "cash buyer" not in line
    assert "my cash buyer" in walkthrough_policy.line(oh, has_buyer=True, photos_online=False)
    assert walkthrough_policy.soften("Could my buyer walk it Monday?", mi) == "Could my local investment partner walk it Monday?"
    assert "contractor" not in walkthrough_policy.soften("my cash buyer can walk it", mi)


def test_michigan_online_line_softened():
    out = walkthrough_policy.line({"state": "MI"}, has_buyer=True, photos_online=True)
    assert "cash buyer" not in out


# -- 2026-12-12 (operator, 2515 S Hanna): buyer-paid closing costs and finished retail remodels ----------------------------------------
from engine import deal_ledger, offer_ladder  # noqa: E402


def _deal(**kw):
    base = {"id": "", "state": "IN", "ask": 160000, "underwriting": {"flex_buyer_max": 128000, "ceiling_evidence": "comps"}}
    base.update(kw)
    return base


def test_buyer_paid_title_comes_off_the_ceiling():
    assert deal_ledger.facts("$130k price point, buyer to pay title fees.")["buyer_pays_closing"]
    plain = offer_ladder.compute(_deal())
    paid = offer_ladder.compute(_deal(facts={"buyer_pays_closing": "buyer to pay title fees"}))
    assert paid.ceiling <= plain.ceiling - 2000
    assert paid.buyer_max - paid.ceiling >= offer_ladder.FEE_FLOOR


def test_a_retail_remodel_gets_no_number_without_a_bid():
    lad = offer_ladder.compute(_deal(retail=True))
    assert not lad.ok and "retail" in lad.why
    assert offer_ladder.next_rung(_deal(retail=True)) is None
