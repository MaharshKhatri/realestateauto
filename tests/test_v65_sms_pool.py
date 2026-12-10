"""v6.5 Part A: the Telnyx number pool. Sticky sender, local presence on first texts, per-number warm-up ramp, no snowshoeing, pool status
and the campaign-assignment check. Invented numbers only (555 exchange)."""
from __future__ import annotations

import json
import re
import random
from datetime import datetime, timedelta, timezone

import pytest

from engine import desk_alerts, national_dnc, sms_gateway, sms_transport as transport
from engine.sms_gateway import (
    OPT_OUT_TEXT, ComplianceLedger, InboundMessage, SMSContact, SMSGateway, SMSPermissionError, SMSSuppressed,
)
from scripts import telnyx_campaign_check as campaign
from test_sms_gateway import FakeProvider, config_for

UTC = timezone.utc
NOW = datetime(2026, 12, 8, 15, tzinfo=UTC)              # 10:00 ET, a Tuesday
CIN, CIN2, COL = "+15135550100", "+15135550101", "+16145550102"    # two Cincinnati numbers and a Columbus one
UNASSIGNED = "+16145550109"
X, Y, Z = "+13135550170", "+13135550171", "+16145550172"


@pytest.fixture
def pool(tmp_path, monkeypatch):
    for name, value in {"DESK_STATE_DIR": tmp_path, "SMS_STATE_DIR": tmp_path, "SMS_TRANSPORT_MODE": "a2p_live",
                        "TELNYX_FROM_NUMBERS": f"{CIN},{CIN2},{COL}", "TELNYX_BRAND_DAILY_CAP": 1000,
                        "TELNYX_TMOBILE_DAILY_CAP": 1000, "TELNYX_CAMPAIGN_MPS": .25}.items():
        monkeypatch.setenv(name, str(value))
    monkeypatch.delenv("SMS_NUMBER_RAMP", raising=False)
    monkeypatch.delenv("SMS_SAME_BODY_PER_DAY", raising=False)
    alerts: list[tuple[str, str, str]] = []
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body, **k: alerts.append((kind, entity, body)) or True)
    gate = {"provisioned": True, "assigned_numbers": [CIN, CIN2, COL], "daily_cap": 1000, "tmobile_daily_cap": 1000, "mps": .25}
    (tmp_path / "telnyx_campaign.json").write_text(json.dumps(gate))
    ComplianceLedger(tmp_path / "sms_compliance.db")        # the gateway tables (inbound / outbound) the sticky lookup reads

    class Pool:
        pass
    p = Pool()
    p.dir, p.gate, p.alerts, p.t = tmp_path, gate, alerts, [NOW]

    def reserve(key, phone, body="Hello there", *, lane="cold", sender=None, market=None, step=20, gate=None, why=None):
        p.t[0] += timedelta(seconds=step)
        return transport.reserve_number(gate or p.gate, key, phone, body, p.t[0], lane=lane, sender=sender, state_dir=tmp_path,
                                        market=market, why=why)

    def settle(key, status="sent"):
        with transport.db(tmp_path) as con:
            con.execute("UPDATE desk_sms SET status=? WHERE id=?", (status, key))
    p.reserve, p.settle = reserve, settle
    return p


def _seed(p, number, day, parts, *, lane="cold", status="sent", phone="+13135550999", n=1):
    with transport.db(p.dir) as con:
        for i in range(n):
            key = f"seed-{number[-4:]}-{day}-{lane}-{i}-{parts}"
            at = datetime.fromisoformat(day + "T09:00:00+00:00").timestamp() + i
            con.execute("INSERT INTO desk_sms VALUES (?,?,?,?,?,?,?,'')", (key, phone, number, day, at, parts, status))
            con.execute("INSERT INTO desk_sms_attempt(id,lane,parent) VALUES (?,?,NULL)", (key, lane))


# -- invariant: the brand / T-Mobile cap is unchanged and is the pool-wide limit ------------------------------------------------------
def test_the_brand_cap_is_one_limit_for_the_whole_pool_and_more_numbers_never_raise_it(pool, monkeypatch):
    monkeypatch.setenv("TELNYX_BRAND_DAILY_CAP", "10")
    monkeypatch.setenv("SMS_NUMBER_RAMP", "100")
    one = {**pool.gate, "assigned_numbers": [CIN], "daily_cap": 10}
    three = {**pool.gate, "daily_cap": 10}
    assert transport.campaign_limits(one) == transport.campaign_limits(three) == (10, .25)
    today = NOW.astimezone(transport.ET).date().isoformat()
    for number in (CIN, CIN2, COL):
        _seed(pool, number, today, 3)                       # 9 of 10 segments used across three numbers, each far under its own cap
    why = []
    assert pool.reserve("over", X, "x" * 200, why=why) is None    # a 2-segment text would make 11 for the pool
    assert "busy" in why
    assert pool.reserve("fits", X, "short") in {CIN, CIN2, COL}   # 10 of 10: the pool's last segment


# -- invariant: a contact never gets texts from two different numbers -----------------------------------------------------------------
def test_every_later_text_to_a_contact_uses_its_first_number(pool):
    first = pool.reserve("x1", X, "First note")
    pool.settle("x1")
    for i in range(3):                                      # make the first number the most used: least-used would pick another
        pool.reserve(f"fill{i}", f"+1313555080{i}", f"Filler {i}", sender=None)
    assert pool.reserve("x2", X, "Second note", step=200) == first
    assert pool.reserve("x3", X, "A reply", lane="reply", sender=first) == first
    why = []
    other = next(n for n in (CIN, CIN2, COL) if n != first)
    assert pool.reserve("x4", X, "Wrong number", lane="reply", sender=other, why=why) is None and why == ["sticky_mismatch"]


def test_the_gateway_refuses_a_second_number_and_picks_the_sticky_one_by_itself(tmp_path):
    gw = SMSGateway(config_for(tmp_path, recipient_daily_cap=10), primary=FakeProvider(), clock=lambda: NOW)
    contact = SMSContact(X, "America/New_York", True, "synthetic_written_opt_in", True)
    gw.ledger.upsert_contact(contact, now=NOW)
    assert gw.send_sms(contact=contact, body="First note about a house.", from_number=COL, idempotency_key="g1", now=NOW).status == "sent"
    with pytest.raises(SMSPermissionError, match="sticky sender"):
        gw.send_sms(contact=contact, body="Another note.", from_number=CIN, idempotency_key="g2", now=NOW + timedelta(hours=25))
    assert gw.ledger.sticky_number(X) == COL
    sent = gw.send_sms(contact=contact, body="Third note.", idempotency_key="g3", now=NOW + timedelta(hours=26))   # no from_number given
    assert sent.status == "sent" and gw.ledger.sticky_number(X) == COL


def test_an_inbound_text_makes_the_number_they_texted_their_number(pool):
    gw = SMSGateway(config_for(pool.dir, recipient_daily_cap=10), primary=FakeProvider(), clock=lambda: NOW)
    gw.receive_inbound(InboundMessage(provider="telnyx", event_id="in-1", message_id="in-1", from_phone=Y, to_phone=COL,
                                      text="Is this about the Columbus house?", received_at=NOW), now=NOW)
    with transport.db(pool.dir) as con:
        assert transport.sticky_sender(con, Y) == COL
    assert pool.reserve("y1", Y, "Thanks for writing back", market="cincinnati_oh") == COL     # never the local Cincinnati number


# -- the sticky number retired: held, one alert ---------------------------------------------------------------------------------------
def test_a_retired_sticky_number_holds_the_text_with_one_alert_and_never_switches(pool):
    first = pool.reserve("z1", Z, "First note")
    pool.settle("z1")
    retired = {**pool.gate, "assigned_numbers": [n for n in (CIN, CIN2, COL) if n != first]}
    why = []
    assert pool.reserve("z2", Z, "Second note", gate=retired, step=200, why=why) is None
    assert why == ["sticky_retired"]
    assert pool.reserve("z3", Z, "Third note", gate=retired, step=20) is None
    stuck = [a for a in pool.alerts if a[0] == "SMS-STUCK"]
    assert len(stuck) == 2 and stuck[0][:2] == stuck[1][:2] and stuck[0][2] == stuck[1][2]   # same key: desk_alerts sends it once
    assert "sender retired" in stuck[0][1] and first[-4:] in stuck[0][1] and first not in json.dumps(stuck) and Z not in json.dumps(stuck)


def test_a_braked_sticky_number_holds_the_text(pool):
    first = pool.reserve("b1", X, "First note")
    pool.settle("b1")
    with transport.db(pool.dir) as con:
        for i in range(25):
            key = f"strike-{i}"
            con.execute("INSERT INTO desk_sms VALUES (?,?,?,?,?,?,'sent','')",
                        (key, f"+1313555090{i % 10}", first, "2026-12-07", (pool.t[0] - timedelta(seconds=60 + i)).timestamp(), 1))
            con.execute("INSERT INTO desk_sms_attempt VALUES (?,'reply',NULL,?)", (key, "40002" if i < 3 else ""))
    why = []
    assert pool.reserve("b2", X, "Second note", step=200, why=why) is None and why == ["sticky_retired"]
    assert any("braked" in a[2] for a in pool.alerts if a[0] == "SMS-STUCK")


# -- invariant: an unassigned number never sends -------------------------------------------------------------------------------------
def test_an_unassigned_number_never_sends_even_when_it_is_the_local_one(pool, monkeypatch):
    monkeypatch.setenv("TELNYX_FROM_NUMBERS", f"{CIN},{UNASSIGNED}")
    gate = {**pool.gate, "assigned_numbers": [CIN]}
    assert transport.pool_numbers(gate) == [CIN]
    assert pool.reserve("u1", Z, "Hi", gate=gate, market="columbus_oh") == CIN
    assert pool.reserve("u2", X, "Hi", gate=gate, lane="reply", sender=UNASSIGNED) is None


# -- local presence (first touches only) ---------------------------------------------------------------------------------------------
def test_a_first_text_prefers_the_market_area_code_then_the_contact_area_code_then_the_least_used(pool):
    today = NOW.astimezone(transport.ET).date().isoformat()
    _seed(pool, COL, today, 5)                               # Columbus is the most used number today
    assert transport.market_codes("columbus_oh") == {"614", "380"}
    assert transport.market_codes({"city": "Columbus", "state": "OH"}) == {"614", "380"}
    assert transport.market_codes("Indianapolis, IN") == {"317", "463"}
    assert pool.reserve("l1", X, "Hi", market={"city": "Columbus", "state": "OH"}) == COL      # the deal's market wins over usage
    assert pool.reserve("l2", Z, "Hi") == COL                                                   # the contact's own 614 area code
    assert pool.reserve("l3", "+13135550180", "Hi", market="detroit_mi") in {CIN, CIN2}         # no 313 number: least used


def test_dispatch_passes_the_row_market_and_a_hold_never_ends_the_batch(pool, monkeypatch):
    items = [({"phone": f"+1313555013{i}", "kind": "buyer", "state": "OH"}, f"k{i}", "Hello", "America/New_York", None) for i in range(3)]
    monkeypatch.setattr(transport, "_program_rows", lambda now, gateway: (items, []))
    outcomes = iter(["held", "held", "sent"])
    called = []
    monkeypatch.setattr(transport, "_dispatch_program", lambda *a, **k: called.append(a[2][1]) or next(outcomes))
    monkeypatch.setattr(transport, "paced_limit", lambda now, cap: 1000)
    gw = SMSGateway(config_for(pool.dir), primary=FakeProvider(), clock=lambda: NOW)
    counts = transport._live_tick(NOW + timedelta(hours=1), gw, 10, sleep=lambda s: None, rng=random.Random(1))
    assert called == ["k0", "k1", "k2"] and counts["sent"] == 1


# -- the per-number warm-up ramp ----------------------------------------------------------------------------------------------------
def test_a_new_number_ramps_25_50_75_100_by_sending_day_and_replies_are_never_capped(pool, monkeypatch):
    monkeypatch.setenv("TELNYX_FROM_NUMBERS", CIN)
    gate = {**pool.gate, "assigned_numbers": [CIN]}
    with transport.db(pool.dir) as con:
        day = NOW.astimezone(transport.ET).date().isoformat()
        assert transport.sending_day(con, CIN, day) == 1 and transport.ramp_cap(con, CIN, day) == 25
    _seed(pool, CIN, NOW.astimezone(transport.ET).date().isoformat(), 25)
    why = []
    assert pool.reserve("r1", X, "Hi", gate=gate, why=why) is None and why == ["ramp"]
    assert pool.reserve("r2", Y, "Reply", gate=gate, lane="reply", sender=CIN) == CIN      # a reply is never capped by the ramp
    for i, day in enumerate(("2026-12-01", "2026-12-02", "2026-12-04")):
        _seed(pool, CIN, day, 1, phone=f"+1313555091{i}")
    with transport.db(pool.dir) as con:
        today = NOW.astimezone(transport.ET).date().isoformat()
        assert transport.sending_day(con, CIN, today) == 4 and transport.ramp_cap(con, CIN, today) == 100
        assert transport.sending_day(con, CIN, "2026-12-02") == 2 and transport.ramp_cap(con, CIN, "2026-12-02") == 50
        assert transport.ramp_cap(con, CIN, "2026-12-04") == 75
    assert pool.reserve("r3", "+13135550184", "Hi", gate=gate) == CIN                     # day 4: 26 of 100
    monkeypatch.setenv("SMS_NUMBER_RAMP", "5,10")
    assert transport.ramp_caps() == [5, 10]


def test_an_established_number_skips_the_ramp_but_stays_under_the_brand_cap(pool, monkeypatch, tmp_path):
    conf = tmp_path / "sms_numbers.yaml"
    conf.write_text('markets: {}\nramp_exempt: ["513*0100"]\n')                 # area code + last 4 of CIN, never a full number
    monkeypatch.setattr(transport, "NUMBERS_CONFIG", conf)
    monkeypatch.delenv("SMS_RAMP_EXEMPT", raising=False)
    assert transport.ramp_exempt(CIN) and not transport.ramp_exempt(CIN2) and not transport.ramp_exempt("+16145550100")
    monkeypatch.setenv("TELNYX_FROM_NUMBERS", CIN)
    monkeypatch.setenv("TELNYX_BRAND_DAILY_CAP", "40")
    gate = {**pool.gate, "assigned_numbers": [CIN], "daily_cap": 40}
    today = NOW.astimezone(transport.ET).date().isoformat()
    _seed(pool, CIN, today, 30)                                                    # day 1: past the 25 ramp
    assert pool.reserve("e1", X, "Hi", gate=gate) == CIN                         # exempt: no ramp hold
    _seed(pool, CIN, today, 9, phone=Z)                                           # 40 of 40 brand-cap segments used
    why = []
    assert pool.reserve("e2", Y, "Hi", gate=gate, why=why) is None and why == ["busy"]   # the brand cap still holds it
    line = next(x for x in transport.pool_lines(NOW, state_dir=pool.dir) if x.strip().startswith("...0100"))
    assert "established: no ramp" in line and "8899" not in line
    monkeypatch.setenv("TELNYX_FROM_NUMBERS", CIN2)
    _seed(pool, CIN2, today, 25)
    gate2 = {**pool.gate, "assigned_numbers": [CIN2], "daily_cap": 1000}
    monkeypatch.setenv("TELNYX_BRAND_DAILY_CAP", "1000")
    why = []
    assert pool.reserve("e3", "+13135550185", "Hi", gate=gate2, why=why) is None and why == ["ramp"]   # not exempt: ramped
    monkeypatch.setenv("SMS_RAMP_EXEMPT", CIN2)                                    # env adds a full number on the VM only
    assert pool.reserve("e4", "+13135550186", "Hi", gate=gate2) == CIN2


def test_the_committed_ramp_exemption_holds_no_full_phone_number():
    text = transport.NUMBERS_CONFIG.read_text(encoding="utf-8")
    assert not re.search(r"\d{7,}|\d{3}[-. ]\d{3}[-. ]\d{4}", text)
    assert "513*8899" in text and "5138899" in transport._exempt_keys()


# -- no snowshoeing: one cold body to at most 40 contacts a day across the pool ---------------------------------------------------------
def test_the_same_cold_body_is_capped_pool_wide_with_the_greeting_removed(pool, monkeypatch):
    monkeypatch.setenv("SMS_SAME_BODY_PER_DAY", "3")
    assert transport.same_body_limit() == 3
    pitch = "I have an as-is house in Columbus that fits a rehab buyer. Still buying there?"
    greetings = ("Hi Ann,", "Hello Bob!", "Hey Cy -", "Hi there,")
    got = [pool.reserve(f"s{i}", f"+1313555020{i}", f"{g} {pitch}") for i, g in enumerate(greetings)]
    assert len({n for n in got[:3]}) >= 2 and all(got[:3])                  # spread over several numbers...
    assert got[3] is None                                                   # ...but the 4th contact is refused pool-wide
    assert transport.body_fingerprint(f"Hi Ann, {pitch}") == transport.body_fingerprint(f"hello   bob! {pitch.upper()}")
    assert pool.reserve("s-reply", "+13135550204", f"Hi Dee, {pitch}", lane="reply", sender=CIN) == CIN   # replies are not cold
    assert pool.reserve("s-other", "+13135550205", "A different note entirely.")
    assert transport.SAME_BODY_GUARD and transport.same_body_limit() == 3


def test_the_default_same_body_cap_is_40(monkeypatch):
    monkeypatch.delenv("SMS_SAME_BODY_PER_DAY", raising=False)
    assert transport.same_body_limit() == 40


# -- invariant: STOP on any number stops the contact on every number ------------------------------------------------------------------
def test_a_stop_on_one_number_stops_the_contact_on_every_number(tmp_path):
    gw = SMSGateway(config_for(tmp_path, recipient_daily_cap=10), primary=FakeProvider(), clock=lambda: NOW)
    contact = SMSContact(X, "America/New_York", True, "synthetic_written_opt_in", True)
    gw.ledger.upsert_contact(contact, now=NOW)
    gw.receive_inbound(InboundMessage(provider="telnyx", event_id="stop-1", message_id="stop-1", from_phone=X, to_phone=COL,
                                      text="STOP", received_at=NOW), now=NOW)
    assert gw.ledger.is_suppressed(X)
    for number in (CIN, COL):
        with pytest.raises(SMSSuppressed):
            gw.send_sms(contact=contact, body="Anything?", from_number=number, idempotency_key=f"after-stop-{number}",
                        now=NOW + timedelta(days=2))


# -- invariants kept: no STOP line, the DNC scrub for listing agents, the consent gate ----------------------------------------------
def test_no_stop_line_is_appended_and_old_ones_are_stripped(tmp_path):
    provider = FakeProvider()
    gw = SMSGateway(config_for(tmp_path, recipient_daily_cap=10), primary=provider, clock=lambda: NOW)
    contact = SMSContact(X, "America/New_York", True, "synthetic_written_opt_in", True)
    gw.ledger.upsert_contact(contact, now=NOW)
    gw.send_sms(contact=contact, body="A note. " + OPT_OUT_TEXT, from_number=COL, idempotency_key="n1", now=NOW)
    assert sms_gateway.APPEND_OPT_OUT is False and transport.append_opt_out() is False
    assert provider.calls and all(OPT_OUT_TEXT not in c["body"] and "STOP" not in c["body"] for c in provider.calls)


def test_listing_agent_texts_still_need_the_national_dnc_scrub(monkeypatch):
    monkeypatch.setattr(national_dnc, "SCRUB", True)
    monkeypatch.setattr(national_dnc, "status", lambda phone, now: "unscrubbed")
    assert transport.dnc_hold({"kind": "listing", "phone": X}, NOW)
    assert not transport.dnc_hold({"kind": "buyer", "phone": X}, NOW)


def test_the_consent_gate_is_untouched(pool, monkeypatch):
    monkeypatch.delenv("SMS_DIRECT_B2B", raising=False)
    gw = SMSGateway(config_for(pool.dir), primary=FakeProvider(), clock=lambda: NOW)
    assert transport.send_program_text(gw, X, "Hi", "c1", NOW, "America/New_York") == ("no_consent", "")


# -- status output and the campaign check: last 4 digits only -----------------------------------------------------------------------
def test_pool_status_shows_each_number_by_its_last_four_digits_with_its_cap(pool, monkeypatch):
    monkeypatch.setenv("TELNYX_FROM_NUMBERS", f"{CIN},{COL},{UNASSIGNED}")
    pool.reserve("p1", X, "Hello")
    st = transport.pool_status(pool.t[0], state_dir=pool.dir, gate={**pool.gate, "assigned_numbers": [CIN, COL]})
    rows = {r["number"]: r for r in st["numbers"]}
    assert set(rows) == {"..." + CIN[-4:], "..." + COL[-4:], "..." + UNASSIGNED[-4:]}
    assert rows["..." + UNASSIGNED[-4:]]["assigned"] is False and rows["..." + COL[-4:]]["area_code"] == "614"
    assert rows["..." + CIN[-4:]]["cap"] == 25 and rows["..." + CIN[-4:]]["sending_day"] == 1
    assert st["brand_cap"] == 1000 and st["pool_used_today"] == 1
    text = json.dumps(st) + "\n".join(transport.pool_lines(pool.t[0], state_dir=pool.dir))
    for full in (CIN, COL, UNASSIGNED, X, CIN[1:], CIN[2:]):
        assert full not in text


def test_pool_status_cli_prints_last_four_only(pool, capsys, monkeypatch):
    monkeypatch.setattr("core.config.load_dotenv", lambda *a, **k: None)
    assert transport.main(["--pool-status"]) == 0
    out = capsys.readouterr().out
    assert "TEXT NUMBERS" in out and "..." + CIN[-4:] in out and CIN not in out and CIN[2:] not in out


def test_the_digest_and_desk_carry_the_pool_lines(pool, monkeypatch):
    from engine import desk, digest_header
    monkeypatch.setattr(digest_header, "ENABLED", True)
    lines = digest_header._texts(NOW)
    assert any(l.startswith("TEXT NUMBERS") for l in lines) and CIN not in "\n".join(lines)
    assert desk._pool_lines(NOW)[0].startswith("TEXT NUMBERS")


def test_the_campaign_check_reports_unassigned_and_unconfigured_numbers_once_per_day(monkeypatch):
    monkeypatch.setenv("TELNYX_FROM_NUMBERS", f"{CIN},{UNASSIGNED}")
    monkeypatch.delenv("SMS_FROM_NUMBER", raising=False)
    gate = {"approved": True, "campaign_id": "C-TEST", "assigned_numbers": [CIN, COL]}
    assert campaign.number_mismatches(gate) == ([UNASSIGNED], [COL])
    sent = []
    counts = campaign.report_mismatches(gate, NOW, emit=lambda kind, entity, body: sent.append((kind, entity, body)))
    assert counts == {"unassigned": 1, "unconfigured": 1}
    assert sent == [("10DLC", "number not on campaign: ..." + UNASSIGNED[-4:], sent[0][2])]
    assert UNASSIGNED not in sent[0][2] and "2026-12-08" in sent[0][2]
    campaign.report_mismatches(gate, NOW + timedelta(hours=3), emit=lambda *a: sent.append(a))
    assert sent[0] == sent[1]                                # the same key the same day: desk_alerts sends it once
    assert campaign.number_mismatches({**gate, "last_error": "number check HTTP 500"}) == ([], [])
    assert "10DLC" in desk_alerts.IMMEDIATE


def test_the_gateway_holds_a_text_whose_sticky_number_left_the_campaign(tmp_path):
    gw = SMSGateway(config_for(tmp_path, recipient_daily_cap=10), primary=FakeProvider(), clock=lambda: NOW)
    contact = SMSContact(X, "America/New_York", True, "synthetic_written_opt_in", True)
    gw.ledger.upsert_contact(contact, now=NOW)
    gw.send_sms(contact=contact, body="First note about a house.", from_number=COL, idempotency_key="h1", now=NOW)
    (tmp_path / "telnyx_campaign.json").write_text(json.dumps({"provisioned": True, "assigned_numbers": [CIN]}))
    with pytest.raises(SMSPermissionError, match="no longer on the campaign"):
        gw.send_sms(contact=contact, body="Second note.", idempotency_key="h2", now=NOW + timedelta(hours=25))
