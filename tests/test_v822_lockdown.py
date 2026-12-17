"""v8.2.2 (2026-12-17): the send lockdown, 1-segment cold buyer texts, cold-text pacing and the "Confirmed" path.

1. Nothing automated leaves the primary mailbox for an outside address; nothing automated reaches the seller side (listing agent, seller,
   title) of a signed / accepted deal by e-mail or text. Only the operator's own sends (`send_lockdown.operator()`, `op-` texts) pass.
2. EMD day 8 never sends the cancellation by itself: the operator signs it.
3. A cold buyer text is one segment, <= 155 characters, no $, link or spam words, six wordings; full numbers go by e-mail / reply 2.
4. Cold program texts are paced across the pool (doubled after a 40002 spam strike).
5. A "Confirmed" that answers our Confirmed ask always takes the buyer path; a crash says what broke instead of "no reply needed".
Every street, phone, name and address here is invented.
"""
from __future__ import annotations

import email.message
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from engine import deal_ledger as dl, desk_state, send_lockdown, sms_cold_copy, sms_negotiator as negotiator  # noqa: E402
from engine import sms_transport as transport  # noqa: E402
from engine.sms_gateway import SMSContact, SMSSellerLocked  # noqa: E402

ET = ZoneInfo("America/New_York")
AGENT = "pat.agent@example-realty.test"
TITLE = "closer@example-title.test"
AGENT_PHONE = "5550102030"
SIGNED = {"id": "d1", "stage": "UNDER_CONTRACT", "street": "12 Example Ave", "state": "OH", "city": "Columbus",
          "agent_email": AGENT, "title_email": TITLE, "agent_phone": AGENT_PHONE}
OPEN = {"id": "d2", "stage": "NEGOTIATING", "street": "9 Sample Rd", "state": "OH", "agent_email": "open@example-realty.test"}

from test_v74_buyer_texts import buyer_flow  # noqa: F401,E402 - fixture
from test_v52_autonomous_sms import BUYER, B  # noqa: E402


@pytest.fixture
def ledger(monkeypatch):
    deals = {"d1": dict(SIGNED), "d2": dict(OPEN)}
    monkeypatch.setattr(dl, "doc", lambda: {"deals": deals})
    from engine import emd_tracker
    monkeypatch.setattr(emd_tracker, "load", lambda: {"active_escrows": []})
    monkeypatch.setattr(send_lockdown, "_internal", lambda: {"me@example-ops.test"})
    send_lockdown.reset()
    yield deals
    send_lockdown.reset()


def _msg(to):
    m = email.message.EmailMessage()
    m["To"] = to
    m["Subject"] = "x"
    m.set_content("x")
    return m


# ---------------------------------------------------------------- 1. e-mail lockdown

def test_primary_never_sends_automated_mail_outside(ledger):
    assert "primary" in send_lockdown.smtp_block(_msg("buyer@example-buyer.test"), primary=True)
    assert send_lockdown.smtp_block(_msg("buyer@example-buyer.test"), primary=False) == ""


def test_internal_mail_from_primary_still_goes(ledger):
    assert send_lockdown.smtp_block(_msg("me@example-ops.test"), primary=True) == ""


def test_seller_side_of_a_signed_deal_is_locked_from_every_mailbox(ledger):
    for addr in (AGENT, TITLE):
        assert "seller side" in send_lockdown.smtp_block(_msg(addr), primary=False)
    assert send_lockdown.smtp_block(_msg("open@example-realty.test"), primary=False) == ""   # a deal still in talks is not locked


def test_operator_sends_pass_both_locks(ledger):
    with send_lockdown.operator():
        assert send_lockdown.smtp_block(_msg(AGENT), primary=True) == ""
    assert send_lockdown.smtp_block(_msg(AGENT), primary=True)


def test_dead_deal_is_not_locked(ledger):
    ledger["d1"]["stage"] = "DEAD"
    send_lockdown.reset()
    assert send_lockdown.smtp_block(_msg(AGENT), primary=False) == ""


def test_send_smtp_refuses_before_signing_in(ledger, monkeypatch):
    import national_autopilot as na
    monkeypatch.setattr(na.mail, "primary_credentials", lambda: pytest.fail("signed in to send a locked message"))
    with pytest.raises(na.DispatchBlocked) as exc:
        na.send_smtp(_msg(AGENT))
    assert exc.value.smtp_phase == "connect"


def test_primary_has_no_automated_cap(monkeypatch):
    import national_autopilot as na
    acct = na.Account(id="primary", user="me@example-ops.test", password="x", primary=True) if "primary" in na.Account.__dataclass_fields__ \
        else None
    if acct is None:
        pytest.skip("Account shape changed")
    assert na.account_cap(acct, {}, datetime(2026, 12, 17, 15, tzinfo=timezone.utc)) == 0


def test_reply_engine_refuses_a_seller_side_reply(ledger):
    assert send_lockdown.email_block([AGENT], primary=False)
    assert send_lockdown.email_block(["buyer@example-buyer.test"], primary=False) == ""


# ---------------------------------------------------------------- 1b. texts

def test_automated_text_to_a_signed_deals_agent_is_refused(ledger):
    assert "seller side" in send_lockdown.sms_block("+1" + AGENT_PHONE, "pitch-1")
    assert send_lockdown.sms_block("+1" + AGENT_PHONE, "op-typed-by-maharsh") == ""
    assert send_lockdown.sms_block("+15550009999", "pitch-1") == ""


def test_gateway_raises_seller_locked(ledger, tmp_path, monkeypatch):
    from test_v52_autonomous_sms import live as _live  # noqa: F401
    from engine import sms_gateway
    assert issubclass(SMSSellerLocked, sms_gateway.SMSPermissionError)


# ---------------------------------------------------------------- 2. EMD day 8

def test_emd_day_8_never_cancels_by_itself():
    from engine import emd_tracker
    assert emd_tracker._manual({"manual_cancel": False})


# ---------------------------------------------------------------- 3. cold copy

LIVE_PITCH = ("Hi Pat, I have a $99,500 cash deal at a DISCOUNT in Columbus. ARV $160K, rehab $25K, spread $40,000.\n\n"
              "URGENT: details at https://example-deals.test. Reply Confirmed.")


@pytest.mark.parametrize("bad", ["a $99,500 house", "see example-deals.com", "cash buyers", "big discount", "a good deal", "urgent",
                                 "one\n\ntwo", "x" * 156])
def test_problems_catches_every_carrier_trigger(bad):
    assert sms_cold_copy.problems(bad)


def test_live_pitch_is_unsafe_and_rewrite_is_one_segment():
    assert sms_cold_copy.problems(LIVE_PITCH)
    deal = {"state": "OH", "city": "Columbus", "cold_area": "North Linden (43211)", "cold_kind": "rental", "beds": 2,
            "facts": {"occupancy": "vacant"}}
    bodies = {sms_cold_copy.cold_sms(deal, "Pat", f"+1555010{n:04d}") for n in range(60)}
    assert len(bodies) >= 4                                            # rotated wordings, never one body for a whole batch
    for body in bodies:
        assert body and not sms_cold_copy.problems(body), body
        assert len(body) <= 155 and sms_cold_copy.segments(body) == 1
        assert "Example Ave" not in body and "$" not in body


def test_michigan_cold_text_names_the_city_only():
    body = sms_cold_copy.cold_sms({"state": "MI", "city": "Detroit", "cold_area": "Detroit (48205)", "beds": 3}, "", "+15550100001")
    assert "Detroit" in body and "48205" not in body and body.startswith("Hi there,")


def test_closing_date_only_on_a_signed_deal():
    base = {"state": "OH", "city": "Columbus", "closing_date": "2026-12-30"}
    assert "Dec 30" not in sms_cold_copy.cold_sms({**base, "stage": "NEGOTIATING"}, "Pat", "+15550100002")
    assert "Dec 30" in sms_cold_copy.cold_sms({**base, "stage": "UNDER_CONTRACT"}, "Pat", "+15550100002")


def test_no_area_means_no_cold_text():
    assert sms_cold_copy.cold_sms({"state": "OH"}, "Pat", "+15550100003") == ""


def test_cold_body_rewrites_only_numbers_that_never_texted_us(monkeypatch):
    deal = {"state": "OH", "city": "Columbus"}
    monkeypatch.setattr(transport, "texted_us", lambda *_a, **_k: False, raising=False)
    out = transport.cold_body(None, "+15550100004", LIVE_PITCH, deal, name="Pat")
    assert out and not sms_cold_copy.problems(out)
    monkeypatch.setattr(transport, "texted_us", lambda *_a, **_k: True, raising=False)
    assert transport.cold_body(None, "+15550100004", LIVE_PITCH, deal, name="Pat") == LIVE_PITCH   # reply #2 keeps full numbers


# ---------------------------------------------------------------- 4. pin / de-dupe

def test_pin_refuses_a_street_as_cold_area(capsys):
    import pin_buyer_price
    assert pin_buyer_price.main(["--street", "12 Example Ave", "--cold-area", "12 Example Ave Columbus"]) == 2


def test_deal_at_risk_lists_each_buyer_once():
    from engine import dispo_ladder
    deal = {"buyers": {
        "+15550100010": {"anti_circumvention_confirmed": True, "name": "Rob Sample", "email": "rob@example-buyer.test"},
        "rob@example-buyer.test": {"anti_circumvention_confirmed": True, "name": "Rob Sample", "phone": "+15550100010"},
        "Sample Homes LLC": {"anti_circumvention_confirmed": True, "name": "Rob Sample"},
        "+15550100011": {"anti_circumvention_confirmed": True, "name": "Lee Example"},
    }}
    assert len(dispo_ladder.confirmed_buyers(deal)) == 4
    assert len(dispo_ladder.unique_confirmed(deal)) == 2


# ---------------------------------------------------------------- 5. "Confirmed"

from test_v52_autonomous_sms import BUYER, NOW, B, live  # noqa: E402,F401
from test_v811_overnight_fixes import mobile  # noqa: E402,F401

OPENER = "Hi, Maharsh here. I have a Dayton 3-bed coming up. Reply Confirmed and I'll text the address."


@pytest.fixture
def pitched(live, mobile, monkeypatch):
    monkeypatch.setattr(negotiator, "ANCHOR_AFTER_CONFIRM", True)      # the v8.1.1 anchor (older modules pin it off)
    """A Dayton deal pitched to a buyer who is in no registry and has no phone link: only the deal's buyer row and our note."""
    monkeypatch.setenv("SMS_DIRECT_B2B", "1")
    monkeypatch.setattr(negotiator.brain, "registry", lambda: [])
    monkeypatch.setattr(negotiator.ac, "api_key", lambda: "")
    mails: list[dict] = []
    monkeypatch.setattr(negotiator, "mail_inbound", lambda env, trace: mails.append(dict(trace)))
    key = dl.upsert("12 Example St", "OH", NOW, city="Dayton", zip="45405", agent_phone="+15550001111", agent_name="Pat Agent",
                    ask=80_000, beds=3, underwriting={"flip_max": 60_000}, stage="FLOOR_CONFIRMED")
    with desk_state.edit(dl.path(), {"deals": {}}) as doc:
        d = doc["deals"][key]
        d.update(buyer_price=65_000, arv=120_000, rehab=15_000, market="Dayton")
        d.setdefault("buyers", {})[BUYER] = {"contact": BUYER, "qualified": True}
    live.gateway.ledger.upsert_contact(SMSContact(BUYER, "America/New_York", True, "documented-verbal"))
    live.now[0] = NOW + timedelta(hours=1)
    status, _ = transport.send_operator_text(live.gateway, BUYER, OPENER, "op-v822-opener", live.now[0], ET)
    assert not str(status).startswith(("held", "email_only")), status
    sender = live.sent[-1].get("from") or B
    return type("Pitched", (), {"key": key, "live": live, "mails": mails, "number": sender})


def test_confirmed_from_an_unregistered_buyer_gets_the_address(pitched):
    live = pitched.live
    count = len(live.sent)
    live.inbound("Confirmed", who=BUYER, number=pitched.number, step=420)
    assert len(live.sent) == count + 1
    reply = live.sent[-1]["text"]
    assert "Which property" not in reply and "Which deal" not in reply
    assert "12 Example St" in reply
    assert pitched.mails[-1]["role"] == "buyer"


def test_a_crash_while_drafting_says_why(pitched, monkeypatch):
    live = pitched.live
    monkeypatch.setattr(negotiator, "_buyer", lambda *a, **k: (_ for _ in ()).throw(KeyError("boom")))
    live.inbound("Confirmed", who=BUYER, number=pitched.number, step=420)
    trace = pitched.mails[-1]
    assert trace["role"] == "buyer" and "KeyError" in trace["why"]


def test_a_short_code_inbound_is_dropped_not_a_500():
    from engine.sms_gateway import _telnyx_inbound
    event = {"data": {"id": "evt-sc", "event_type": "message.received",
                      "payload": {"id": "m1", "from": {"phone_number": "61678"}, "to": [{"phone_number": "+15550100099"}],
                                  "text": "Carrier notice"}}}
    assert _telnyx_inbound(event, now=datetime(2026, 12, 17, 17, tzinfo=timezone.utc)) is None


SHOWING = ("Showings: licensed agents (or buyers with one) book through CSS and enter with the Supra key today or tomorrow; "
           "direct walkthroughs coordinated by confirmed appointment.")


def test_buyer_reply_on_a_pinned_deal_carries_the_showing_options(pitched, monkeypatch):
    monkeypatch.setattr(dl, "PIN_PRICE", True)
    with desk_state.edit(dl.path(), {"deals": {}}) as doc:
        doc["deals"][pitched.key].update(buyer_price_pin=99_500, buyer_disclosures=["Cash, as-is, Dec 30 close.", SHOWING])
    live = pitched.live
    live.inbound("Confirmed", who=BUYER, number=pitched.number, step=420)
    reply = live.sent[-1]["text"]
    assert "Supra" in reply and "confirmed appointment" in reply
    assert "I'll be there" not in reply and "meet you" not in reply.lower()
    count = len(live.sent)
    live.inbound("Got it, what's the ARV?", who=BUYER, number=pitched.number, step=300)
    if len(live.sent) > count:
        assert "Supra" not in live.sent[-1]["text"]                   # once per buyer unless they ask how to get in


def test_a_buyer_packet_never_falls_back_to_the_primary(buyer_flow, monkeypatch):
    """No pool mailbox free: the packet waits (PACKET-NEEDED) and the buyer still gets a text; nothing leaves from the primary."""
    from engine import free_lead_sourcing as source

    na = source._na()
    monkeypatch.setattr(na, "pool_sender", lambda _now: None)
    live = buyer_flow.live
    live.inbound("Confirmed", who=BUYER, number=B)
    before_packets, before_texts = len(buyer_flow.packets), len(live.sent)
    live.inbound("Send it to pat.sample@buyers.example.com", who=BUYER, number=B, step=600)
    assert len(buyer_flow.packets) == before_packets
    assert len(live.sent) > before_texts


def test_buyer_copy_on_a_signed_deal_never_names_the_inspection_deadline(monkeypatch):
    from engine import contract_blast, emd_tracker
    deal = {"street": "14 Example Ave", "stage": "UNDER_CONTRACT", "contract_executed": True}
    monkeypatch.setattr(emd_tracker, "load", lambda: {"active_escrows": [
        {"id": "d1", "street": "14 Example Ave", "effective_date": "2026-12-09", "inspection_days": 10}]})
    end = emd_tracker.deadlines("2026-12-09", 10)["end"]
    text = ("Hi Pat, as-is rental in Columbus.\n"
            f"Heads up, we need a buyer by {end:%b} {end.day} or the deal is gone. Offers by Fri Dec 18 at 5:00 PM ET.\n"
            "Our inspection period ends soon, so act now.\n"
            "Licensed agents can schedule anytime today or tomorrow through CSS/Supra.")
    out = contract_blast.scrub_buyer_deadline(text, deal, "d1")
    assert f"{end:%b} {end.day}" not in out and "inspection" not in out.lower()
    assert "Offers by Fri Dec 18 at 5:00 PM ET." in out and "CSS/Supra" in out
    assert contract_blast.scrub_buyer_deadline(text, {"stage": "NEW"}, "") == text      # nothing to protect before a contract


def _acct(aid, user):
    return type("A", (), {"id": aid, "user": user, "primary": aid == "primary"})()


def test_a_catch_all_buyer_goes_from_a_gmail_pool_never_parked(monkeypatch):
    from engine import cold_guard, desk_dispatch
    na = desk_dispatch._na()
    monkeypatch.setattr(na, "suppression_reason", lambda *_a, **_k: "")
    monkeypatch.setattr(na, "is_suppressed", lambda *_a, **_k: False)
    monkeypatch.setattr(cold_guard, "risky_address", lambda _d: "")
    monkeypatch.setattr(cold_guard, "dead_domain", lambda _d: "")
    monkeypatch.setattr(na, "recipient_verdict", lambda _i: "CATCH_ALL_OR_SMS_ONLY")
    monkeypatch.setattr(na, "is_workspace", lambda a: a.id == "pool7")
    now = datetime(2026, 12, 17, 18, tzinfo=timezone.utc)
    dest = "pat@buyers.example.com"
    assert desk_dispatch.cold_send_block(dest, {}, now, account=_acct("pool1", "a@gmail.com")) == ""
    assert desk_dispatch.cold_send_block(dest, {}, now, account=_acct("pool7", "b@ws.example.com")) == desk_dispatch.CATCH_ALL_NEEDS_GMAIL
    assert desk_dispatch.cold_send_block(dest, {}, now, account=_acct("primary", "c@gmail.com")) == desk_dispatch.CATCH_ALL_NEEDS_GMAIL
    monkeypatch.setattr(na, "recipient_verdict", lambda _i: "INVALID_BLOCKED")
    assert desk_dispatch.cold_send_block(dest, {}, now, account=_acct("pool1", "a@gmail.com")).startswith("recipient_not_verified")


def test_listing_api_only_for_active_deals(monkeypatch):
    from engine import buyer_targets, listing_intel
    now = datetime(2026, 12, 17, 18, tzinfo=timezone.utc)
    monkeypatch.setattr(buyer_targets, "negotiating", lambda *_a, **_k: True)
    assert not listing_intel.warm({"stage": "OFFER_SENT"}, now)
    assert listing_intel.warm({"stage": "UNDER_CONTRACT"}, now)


# -- the 1:17 PM strike: a restart must not clear a spam hold ------------------------------------------------------------------------
from test_v65_sms_pool import CIN, CIN2, COL, NOW as POOL_NOW, X as POOL_X, pool  # noqa: E402,F401


def _strike(p, number, minutes_ago):
    from engine import deal_ledger, sms_transport as transport
    with transport.db(p.dir) as con:
        con.execute("INSERT INTO desk_sms_spam VALUES (?,?,?)",
                    (deal_ledger.digits(number), (p.t[0] - timedelta(minutes=minutes_ago)).timestamp(), "40002"))


def test_two_spam_strikes_hold_the_cold_lanes_for_24_hours_even_after_the_brake_clock_lapses(pool, monkeypatch):
    from engine import sms_transport as transport
    for number in (CIN, CIN2, COL):
        _strike(pool, number, 95)
        _strike(pool, number, 40)                      # the 30-minute brake clock has lapsed: the old code sends again
    with transport.db(pool.dir) as con:
        assert not transport.carrier_brake(con, CIN, pool.t[0])["throttled"]
    why = []
    assert pool.reserve("hold-1", POOL_X, "Quick question about a house", why=why) is None and "spam_hold" in why
    assert pool.reserve("hold-2", "+13135550177", "Thanks for writing back", lane="reply", sender=CIN) == CIN      # answers still go
    pool.t[0] += timedelta(hours=24)
    assert pool.reserve("hold-3", "+13135550178", "Quick question about a house") is not None       # 24 h after the last strike


def test_without_the_hold_the_old_code_sends_a_cold_text_right_after_the_brake_clock_lapses(pool, monkeypatch):
    from engine import sms_transport as transport
    monkeypatch.setattr(transport, "SPAM_HOLD", False)
    for number in (CIN, CIN2, COL):
        _strike(pool, number, 95)
        _strike(pool, number, 40)
    assert pool.reserve("old-1", POOL_X, "Quick question about a house") is not None              # what went at 1:17 PM


def test_one_spam_strike_alone_never_holds_a_number(pool):
    for number in (CIN, CIN2, COL):
        _strike(pool, number, 40)
    assert pool.reserve("one-1", POOL_X, "Quick question about a house") is not None
