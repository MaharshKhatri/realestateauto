"""P0 patch 2026-12-01 (compact, mocked, no network): (a) a Voice "stop" after "send it" raises no [CALL-NOW] and is suppressed first, (b) a broker's signature never triggers
TITLE_LIEN, (c) "what is your best offer?" is PRICE_REQUEST and one conversation keeps one active draft, (d) an empty / "US" state fails closed and Texas never says an
interest is already held before a contract, (e) a mailbox that fails its authenticated read turns the watchdog and --status unhealthy."""
from __future__ import annotations

import email as _email
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "deploy"))

from test_auto_negotiator import MON_10, FakeIO, hub, inb, seed  # noqa: E402,F401  (the reply-engine fixtures)
from test_national_autopilot import JOY_BOOK, SAT, gv_raw, na  # noqa: E402,F401  (the sender + Voice fixtures)


# -- (a) Voice / e-mail opt-out ------------------------------------------------------------------------------------------------------------
def voice(na, text, mid, *, num="16145550142", name="Joy Marshall", st=None, alerts=None):
    hdr = _email.message_from_bytes(gv_raw(text, mid, name=name, num=num))
    alerts = alerts if alerts is not None else []
    return na.process_voice(hdr, text, st if st is not None else na.load_state(), JOY_BOOK, SAT, lambda s, b: alerts.append(s)), alerts


def test_a_voice_stop_after_send_it_raises_no_call_now_and_is_saved_before_anything_else(na, monkeypatch):
    monkeypatch.setattr(na, "HOT_ALERTS", True)
    st = na.load_state()
    alerts: list[str] = []
    voice(na, "Send it over, I'm interested", "<g1@x>", st=st, alerts=alerts)
    assert len(alerts) == 1 and alerts[0].startswith("[CALL-NOW]")                 # the earlier "send it" was a hot text
    out, _ = voice(na, "Stop", "<g2@x>", st=st, alerts=alerts)
    assert len(alerts) == 1 and out["stop"] == ["joy.marshall@kingthompson.example.com"]       # the later stop: NO second [CALL-NOW]
    disk = na.load_state()                                                         # suppressed on the GLOBAL list and already saved to disk
    assert "joy.marshall@kingthompson.example.com" in disk["do_not_contact"] and "6145550142" in disk["do_not_contact_phones"]
    out, _ = voice(na, "Actually send it over", "<g3@x>", st=disk, alerts=alerts)
    assert len(alerts) == 1                                                        # a suppressed contact never raises [CALL-NOW] again
    assert na.is_opt_out("Send it over please.\nStop") and na.is_opt_out("no more") and not na.is_opt_out("Please send it over, don't stop by")


def test_a_voice_stop_from_an_unattributed_number_still_raises_no_alert(na, monkeypatch):
    monkeypatch.setattr(na, "HOT_ALERTS", True)
    out, alerts = voice(na, "STOP", "<g9@x>", num="16465994311", name="")
    assert alerts == [] and "6465994311" in na.load_state()["do_not_contact_phones"]


def test_the_operators_own_numbers_are_never_counterparty_contacts(na, monkeypatch):
    monkeypatch.setattr(na, "HOT_ALERTS", True)
    text = "Call me at 908-720-2505 or (732) 630-9417 or my cell 313-555-0142."
    assert na.phones_in(text) == ["(313) 555-0142"]
    assert na.hra.is_operator_phone("+1 (908) 720-2505") and na.hra.is_operator_phone("7326309417") and not na.hra.is_operator_phone("3135550142")
    out, alerts = voice(na, "hello", "<g7@x>", num="19087202505", name="")
    assert out["new"] is False and out["how"] == "operator" and alerts == [] and na.gv.load(na.GV_PATH)["events"] == []


def test_a_global_suppression_is_saved_by_address_and_firm_and_a_second_call_adds_nothing(na):
    st = na.load_state()
    assert na.suppress_global(st, addresses={"a@firm.example.com"}, domains=["firm.example.com"], reason="opt_out:email", now=SAT) == 2
    assert na.suppress_global(st, addresses={"a@firm.example.com"}, domains=["firm.example.com"], reason="opt_out:email", now=SAT) == 0
    disk = na.load_state()
    assert na.is_suppressed(disk, "A@firm.example.com") and na.is_suppressed(disk, "other@firm.example.com") and not na.is_suppressed(disk, "x@elsewhere.example.com")
    assert disk["suppression_log"][0]["reason"] == "opt_out:email" and "a@firm.example.com" not in str(disk["suppression_log"])


# -- (b) signature stripping, (c) PRICE_REQUEST and one active draft ---------------------------------------------------------------------------
BROKER = ("You're welcome, understood. How will showings be coordinated?\n\n\n\nShane Parker-Broker\n\nSFR(Short Sales and Foreclosure Resource Certification), "
          "RSPS(Resort and Second Home Specialist)\n\nS&P Realty\n\nOffice:(734) 333-7219\n\nCell:(313) 454-8608")


def test_a_broker_signature_with_foreclosure_never_triggers_title_lien(hub):
    v = hub.an.classify(inb(hub, BROKER), track="deal", state="MI")
    assert "Foreclosure" not in v.core and v.scenario != "TITLE_LIEN" and "lien / title" not in " ".join(v.reasons)
    real = hub.an.classify(inb(hub, "Available, but the seller is in foreclosure.\n\nShane Parker-Broker\nCell: (313) 454-8608"), track="deal", state="MI")
    assert real.scenario == "TITLE_LIEN"                                          # the same word in the MESSAGE still counts


def test_what_is_your_best_offer_is_a_price_request_not_a_price_floor(hub):
    an = hub.an
    v = an.classify(inb(hub, "What is your best offer?"), track="deal", state="MI")
    assert v.scenario == "PRICE_REQUEST" and not v.auto_ok and "PRICE_FLOOR" not in v.reasons
    assert "$" not in an.compose("PRICE_REQUEST", state="MI", first="Pat", street="x") and an.compose("PRICE_REQUEST", state="MI", first="Pat", street="x")
    assert an.classify(inb(hub, "Seller wants $150,000. What is your best offer?"), track="deal", state="MI").scenario == "PRICE_FLOOR"      # a seller number is still a floor
    assert an.classify(inb(hub, "Yes. Make an offer."), track="deal", state="MI").scenario == "AUTO_QUAL"                                   # a plain invitation is unchanged


def test_one_conversation_keeps_one_active_draft_and_a_manual_reply_invalidates_it(hub):
    an = hub.an
    seed(hub)
    io = FakeIO(hub)
    rec = {"street": "4357 W Philadelphia St", "state": "MI", "track": "deal"}
    first = inb(hub, "What is your best offer?", uid=1)
    second = inb(hub, "Following up: what is your best offer?", uid=2)
    for m in (first, second):
        an.queue_for_approval(m, an.classify(m, track="deal", state="MI"), rec, io=io, now=MON_10, mode="iron", state="MI")
    items = an.load_approvals()["items"]
    assert [i["status"] for i in items] == ["superseded", "pending"] and items[0]["superseded_by"] == items[1]["id"]      # the older draft is dead, ONE is active
    io.sent_msgs["pool3"] = [(MON_10, ["agent@brokerage.example.com"])]                                                    # the operator then answered by hand in Gmail
    assert an.invalidate_stale_drafts(io, MON_10) == 1
    assert [i["status"] for i in an.load_approvals()["items"]] == ["superseded", "superseded"]
    with pytest.raises(SystemExit):
        hub.mh.main(["--approvals", "send", str(items[1]["id"]), "--dry-run"])                                              # a superseded draft can't be approved


def test_an_engine_pass_records_the_opt_out_globally_before_it_queues_anything(hub):
    seed(hub)
    io = FakeIO(hub, {("pool3", "inbox"): [inb(hub, "Send it over.\nStop", uid=1)]})
    hub.an.run_once(MON_10, io=io, st_main=hub.na.load_state(), queue=[], partners=[])
    disk = hub.na.load_state()
    assert "agent@brokerage.example.com" in disk["do_not_contact"] and disk["suppression_log"][-1]["reason"] == "opt_out:engine"


# -- (d) state gate and Texas wording ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("state", ["", None, "US", " us ", "USA"])
def test_an_empty_missing_or_generic_state_fails_closed_for_property_specific_outreach(na, state):
    deal = {"state": state, "track": "deal", "body": "Hi Pat, is 14 Example St still available?", "street": "14 Example St"}
    assert "no real state" in (na.state_block(deal) or "")
    assert "no real state" in (na.state_block({**deal, "track": "partner", "body": "Is 14 Example St for sale? I buy cash."}) or "")      # a buyer note naming a property too
    assert na.state_block({"state": state, "track": "partner", "body": "x"}) is None                                                      # a pure buy-box question names no property


def test_a_real_state_is_still_judged_by_its_own_rule(na):
    assert "blocked state" in na.state_block({"state": "NJ", "track": "deal", "body": "Is it available?"})


def test_texas_never_says_an_interest_is_held_before_a_contract_is_executed():
    from engine import state_rules as sr
    assert "holds no interest" in sr.tx_equitable_line(False) and "holds only an equitable interest" not in sr.tx_equitable_line(False)
    assert sr.tx_equitable_line(True) == sr.TX_EQUITABLE_LINE
    assert sr.disclosure_line("TX") == sr.TX_PRECONTRACT_LINE and sr.disclosure_line("TX", executed=True) == sr.TX_EQUITABLE_LINE
    assert not sr.acquisition_executed(None) and not sr.acquisition_executed(SimpleNamespace(stage="OFFER_SENT_TO_AGENT", contract_date=None))
    assert sr.acquisition_executed(SimpleNamespace(stage="NEGOTIATING", contract_date=datetime(2026, 12, 1))) and sr.acquisition_executed({"stage": "UNDER_CONTRACT"})
    assert sr.acquisition_executed({"contract_executed": True}) and not sr.acquisition_executed({"contract_executed": "yes"})       # only the boolean True counts


# -- (e) watchdog / --status per-mailbox authenticated read ---------------------------------------------------------------------------------------
def pool_env(monkeypatch):
    monkeypatch.setenv("POOL_SMTP_1_USER", "pool1@example.com")
    monkeypatch.setenv("POOL_SMTP_1_PASS", "abcdabcdabcdabcd")


def test_tick_poll_stamps_last_auth_read_ok_only_after_a_successful_read_and_counts_failures(na, monkeypatch):
    pool_env(monkeypatch)

    def poll(st, book, now, summarize, account=None, **kw):
        if account is not None and not account.primary:
            raise ConnectionError("LOGIN failed")
        return {"checked": 0, "replies": 0, "bounces": 0, "hard": 0, "auto": 0}

    monkeypatch.setattr(na, "poll_inbox", poll)
    monkeypatch.setattr(na, "poll_spam", lambda *a, **k: {})
    monkeypatch.setattr(na, "with_retry", lambda fn: fn())
    st = na.load_state()
    for i in range(2):
        na.tick_poll(SAT + timedelta(minutes=10 * i), st, [])
    acc = na.load_state()["accounts"]
    assert acc["primary"]["last_auth_read_ok"] and acc["primary"]["poll_fail"] == 0
    assert "last_auth_read_ok" not in acc["pool1"] and acc["pool1"]["poll_fail"] == 2 and acc["pool1"]["last_auth_error"] == "ConnectionError"
    health = na.mailbox_read_health(na.load_state(), SAT + timedelta(minutes=20))
    assert health["primary"]["healthy"] and not health["pool1"]["healthy"] and "2 failed authenticated reads" in health["pool1"]["why"]


def test_status_reports_red_when_any_mailbox_fails_authenticated_reads(na, monkeypatch, capsys):
    pool_env(monkeypatch)
    st = na.load_state()
    na.acct_state(st, "pool1")["poll_fail"] = 3
    na.acct_state(st, "pool1")["last_auth_error"] = "IMAP4error"
    na.save_state(st)
    na.cmd_status(SimpleNamespace(json=True))
    out = capsys.readouterr().out
    assert '"health": "RED: pool1' in out and "failed authenticated reads" in out


def test_the_cloud_watchdog_turns_unhealthy_when_a_mailbox_fails_authenticated_reads_even_while_the_sender_polls():
    import cloud_watchdog as cw
    now = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
    unit = cw.Unit(wanted=True, state="active", age_seconds=99_999)
    ok = cw.Probes(unit=unit, last_poll=now - timedelta(minutes=2), mailbox_reads=[{"id": "primary", "fails": 0, "last_ok": (now - timedelta(minutes=2)).isoformat()}])
    assert cw.decide(ok, now, {}) == []
    bad = cw.Probes(unit=unit, last_poll=now - timedelta(minutes=2),                                   # the attempt stamp is fresh: the daemon "polls" every 5 minutes
                    mailbox_reads=[{"id": "primary", "fails": 0, "last_ok": now.isoformat()}, {"id": "pool2", "fails": 3, "last_ok": (now - timedelta(hours=2)).isoformat(), "error": "IMAP4error"}])
    problems = cw.decide(bad, now, {})
    assert [p.key for p in problems] == ["mailbox-auth:pool2"] and "pool2" in problems[0].text and "IMAP4error" in problems[0].text
    stale = cw.Probes(unit=unit, last_poll=now - timedelta(minutes=2), mailbox_reads=[{"id": "pool1", "fails": 1, "last_ok": (now - timedelta(minutes=40)).isoformat()}])
    assert [p.key for p in cw.decide(stale, now, {})] == ["mailbox-stale:pool1"]
    assert cw.status_text(now, bad, {})["mailbox_reads"]["pool2"] == "FAILING x3" and any("mailbox-auth:pool2" in x for x in cw.status_text(now, bad, {})["problems"])
    assert cw.probe_mailbox_reads(Path("/nonexistent/state.json")) == []
