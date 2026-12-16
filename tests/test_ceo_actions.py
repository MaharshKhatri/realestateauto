"""v8.0.1 production-shaped fixtures. No network, real state or outbound mail."""
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from engine import buyer_first, ceo_actions as ceo, deal_ledger, desk_state
from engine.auto_negotiator import Inbound
from scripts import autonomy_hooks, live_vm_smoke_test as smoke, v80_state_cleanup as cleanup

NOW = datetime(2026, 12, 14, 8, 30, tzinfo=ceo.ET)
AT = (NOW - timedelta(hours=1)).isoformat()
STREET = "120 Example St"
KEY = "acacacacacacacac"
AGENT = "agent@example.test"
PHONE = "+16145550100"
BUYER = "buyer@example.test"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    for name in ("NATIONAL_AUTOPILOT_STATE_DIR", "DESK_STATE_DIR", "CEO_STATE_DIR"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.delenv("SMTP_USER", raising=False)
    monkeypatch.setattr(buyer_first, "_METRO_MEMO", {})
    monkeypatch.setattr(ceo.buyer_targets, "queue_places", lambda: {})
    monkeypatch.setattr(ceo.evidence.mail._na(), "load_thread_status", lambda: {})
    registry(tmp_path, 10)


def registry(root, n):
    buyers = [{"email": f"cash{i}@example.test", "market": "Columbus", "box": "Columbus 43215"} for i in range(n)]
    buyers.extend([buyers[0], {"email": "other@example.test", "market": "Miami", "box": "33101"}])
    (root / "verified_buyers.json").write_text(json.dumps({"buyers": buyers}))


def save(**fields):
    deal = dict(id=KEY, street=STREET, state="OH", city="Columbus", zip="43215", stage="FLOOR_CONFIRMED",
                agent_email=AGENT, agent_phone=PHONE, agent_name="Agent", last_seller_at=AT,
                last_said="Please send a written offer and POF.", facts={"price_floor": 80000},
                underwriting={"flip_max": 105000, "arv": 160000})
    deal.update(fields)
    deal_ledger.path().write_text(json.dumps({"deals": {KEY: deal}}))
    return deal


def msg(sender, subject, text="", at=AT, mid="<request@test>", **kw):
    return Inbound("primary", "inbox", 1, mid, sender, "", subject, ceo.stamp(at), text, **kw)


def execute(now=NOW, messages=()):
    sent = []
    output = ceo.run(now, dry_run=False, messages=messages, send=lambda s, b: sent.append((s, b)))
    assert output == sent
    return sent


def rows():
    with sqlite3.connect(desk_state.directory() / ceo.DB) as db:
        return db.execute("SELECT kind,status FROM tasks ORDER BY kind").fetchall()


def test_metro_requires_ten_distinct_verified_local_buyers(tmp_path):
    registry(tmp_path, 9)
    save()
    assert not execute()
    assert not rows()


@pytest.mark.parametrize("fields", [
    {"facts": {"price_floor": 150000}}, {"facts": {}}, {"retail_firm": True}, {"stage": "DEAD"},
    {"stage": "ASSIGNED_CLOSED"}, {"stage": "UNDER_CONTRACT"}, {"last_said": "It is currently in contract."},
    {"last_said": "Seller is firm at list. Please send a written offer."},
    {"last_said": "What is your verbal offer?"}, {"last_said": "Please confirm condition."},
    {"last_said": "Please follow up."}, {"agent_email": ""}, {"last_said": "Don't send a written offer."},
    {"offer_letters": {"draft": {"status": "pending"}}},
])
def test_no_junk_or_incomplete_tasks(fields):
    save(**fields)
    assert not execute()


def test_dry_run_exact_cli_and_mail_route(tmp_path, monkeypatch, capsys):
    save()
    preview = ceo.run(NOW)
    assert not (tmp_path / ceo.DB).exists()
    subject, body = preview[0]
    assert subject == "[CEO-ACTION] Today's Mandatory Steps (2026-12-14)"
    assert all(t in body for t in ("ACTION #1", "Why:", "Exact Steps\n1.", "\n2.", "\n3.", "Copy-Paste Script / Email",
                                   AGENT, "$80,000", "FundSmart", "DoubleClose.com", "Axelrad", "12-pt boldface", "5301.95"))
    assert KEY not in body and "FLOOR_CONFIRMED" not in body
    na = ceo.evidence.mail._na()
    sent = []
    monkeypatch.setenv("OPERATOR_ALERT_EMAIL", "operator@example.test")
    monkeypatch.setattr(na, "load_accounts", lambda: [na.Account("primary", "out@example.test", "pw", True)])
    monkeypatch.setattr(na, "send_smtp", lambda m, **kw: sent.append((m["To"], m["Subject"], m.get_content().rstrip())))
    assert ceo.run(NOW, dry_run=False, messages=[]) == preview
    assert sent == [("operator@example.test", subject, body)]
    assert not ceo.run(NOW)
    assert not execute(NOW + timedelta(minutes=2))
    assert not execute(NOW + timedelta(hours=23, minutes=59))
    assert execute(NOW + timedelta(days=1)) == [(subject.replace("14", "15"), body)]
    monkeypatch.setattr(ceo, "run", lambda **kw: preview)
    ceo.main(["--dry-run"])
    assert capsys.readouterr().out == f"Subject: {subject}\n\n{body}\n\n"


def test_signed_deal_bid_and_walkthrough_only_inside_window():
    save(stage="UNDER_CONTRACT", buyers={BUYER: {"committed_price": 110000, "replied_at": AT,
                                                "booked_slot": (NOW + timedelta(days=1)).isoformat()}})
    assert not execute(NOW.replace(hour=7))
    subject, body = execute(NOW.replace(hour=8, minute=0))[0]
    assert subject == f"[CEO-ACTION] URGENT: {STREET}"
    assert "ACTION #2" in body and "$110,000" in body and BUYER in body and "walkthrough" in body
    assert not execute()
    assert not execute(NOW.replace(hour=20, minute=1))
    new = msg(BUYER, STREET, "I can do $115,000", at=NOW.isoformat())
    assert "$115,000" in execute(NOW.replace(hour=20, minute=0), [new])[0][1]


def test_submitted_offer_business_days_and_response():
    # Tuesday through Monday is four business days. Wednesday through Monday is three.
    def submit(days, last="2026-12-01"):
        save(last_said="", last_seller_at=last, offer_letters_sent={"a": {"price": 80000, "recipient": AGENT,
             "sent_at": (NOW - timedelta(days=days)).isoformat()}})
    submit(5)
    assert not ceo.run(NOW)
    submit(6)
    body = execute()[0][1]
    assert body.split("Copy-Paste Script / Email\n")[1].count("\n") == 0
    submit(6, AT)
    assert not execute(NOW + timedelta(days=1))
    assert rows() == [("nudge", "DONE")]


def test_sent_cache_completion_scoped_to_recipient_address_and_time(tmp_path):
    save()
    assert execute()
    def sent(at, to, subject):
        (tmp_path / "sent_mailbox_cache.json").write_text(json.dumps({"pool1": {"messages": [
            [at.isoformat(), [to], subject, "<sent>", []]]}}))
    for i, (at, to, subject) in enumerate([(NOW, BUYER, STREET + " offer"), (NOW, AGENT, "Other offer"),
                                            (NOW - timedelta(days=1), AGENT, STREET + " offer"),
                                            (NOW, AGENT, STREET + " photos")]):
        sent(at, to, subject)
        assert not execute(NOW + timedelta(hours=i+1))
        assert rows() == [("offer", "SENT")]
    sent(NOW, AGENT, "Written offer and proof of funds — " + STREET)
    assert not execute(NOW + timedelta(days=1))
    assert rows() == [("offer", "DONE")]


def test_call_script_and_sms_completion(tmp_path):
    save(last_said="Please call me.")
    (tmp_path / "calls_owed.json").write_text(json.dumps({"calls": {KEY: {"asked_at": AT, "phone": PHONE, "who": "Agent"}}}))
    body = execute()[0][1]
    assert PHONE in body and "2 minutes" in body and "$80,000" in body
    assert body.split("Copy-Paste Script / Email\n")[1].count(".") == 1
    with sqlite3.connect(tmp_path / "sms_compliance.db") as db:
        db.execute("CREATE TABLE sms_history(id,phone,body,at,direction)")
        db.execute("INSERT INTO sms_history VALUES('1',?,?,?,'out')", (PHONE, "Returning your call about " + STREET, NOW.isoformat()))
    assert not execute(NOW + timedelta(days=1))
    assert rows() == [("call", "DONE")]


@pytest.mark.parametrize("domain,platform", [("dotloop.com", "Dotloop"), ("na2.docusign.net", "DocuSign")])
def test_signature_request_and_matching_completion(domain, platform):
    save(state="TN", stage="UNDER_CONTRACT")
    sender = "sign@" + domain
    request = msg(sender, "Please sign: Purchase Agreement " + STREET, bulk=True)
    body = execute(messages=[request])[0][1]
    assert platform in body and "Purchase Agreement" in body and "66-4-403" in body
    done = msg(sender, "Completed: Purchase Agreement " + STREET, at=NOW.isoformat(), mid="<done>")
    assert not execute(NOW + timedelta(days=1), [request, done])
    assert rows() == [("signature", "DONE")]


@pytest.mark.parametrize("sender,subject,text,expected", [
    ("escrow@rresohio.com", STREET, "Please review the settlement statement.", "Respond to title"),
    ("officer@resourceres.com", STREET, "Please wire the EMD.", "independently verified"),
    ("mail@investorlift.com", "New inquiry " + STREET, "Interested in this property", "InvestorLift"),
    ("16145550111.16145550122.abc@txt.voice.google.com", "New text message", STREET + " available?", "Google Voice"),
    ("buyer@example.test", "Offer on " + STREET, "I can do $105k", "$105,000"),
    ("notify@donotcall.gov", "DNC registration confirmation required", "Confirm by Friday", "FTC"),
])
def test_live_mail_triggers_only(sender, subject, text, expected):
    save(stage="UNDER_CONTRACT", buyers={BUYER: {}})
    event = msg(sender, subject, text)
    assert expected in execute(NOW.replace(hour=11), [event])[0][1]


def test_no_spoofs_telemetry_or_stale_mail():
    save(stage="UNDER_CONTRACT")
    assert not execute(messages=[msg("escrow@rresohio.com.attacker.test", STREET, "Please review"),
                                 msg("notify@dotloop.com", STREET, "Please sign", at="2020-01-01"),
                                 msg("noreply@investorlift.com", STREET, "Your weekly report"),
                                 msg("notify@rresohio.com", STREET, "Thanks, received."),
                                 msg("notify@dotloop.com", "Please sign: unrelated document"),
                                 msg("operator@example.test", "[BUYER-SLA] " + STREET, "Offer $100000")])


def test_inspection_dates_use_escrow_business_days_and_skip_expired(tmp_path):
    save(stage="UNDER_CONTRACT", contract_price=95000, buyer_price=103000)
    path = tmp_path / "emd_ledger.json"
    path.write_text(json.dumps({"active_escrows": [{"deal": KEY, "effective_date": "2026-12-10", "inspection_days": 5}]}))
    assert not execute(NOW - timedelta(days=3))
    assert "reduced assignment price" in execute()[0][1]
    assert not execute(NOW + timedelta(days=4))


def test_schedule_and_timeout(monkeypatch):
    na = ceo.evidence.mail._na()
    assert "engine/ceo_actions.py" in na.hook_modules() and na.HOOKS["ceo_actions"]["every"] == 15
    commands = []
    monkeypatch.setattr(autonomy_hooks.Path, "exists", lambda p: p.name == "CLOUD_ACTIVE")
    monkeypatch.setattr(autonomy_hooks.subprocess, "run", lambda cmd, **opts: commands.append((cmd, opts)))
    ceo.scheduled(NOW)
    assert commands[0][0][-3:] == ["-m", "engine.ceo_actions", "--run"] and commands[0][1]["timeout"] == 60


def test_cleanup_locked_idempotent_and_smoke(tmp_path):
    old = (NOW - timedelta(hours=2, seconds=1)).isoformat()
    fresh = (NOW - timedelta(hours=2)).isoformat()
    a = {"kind": "pitch", "status": "pending", "at": old, "to": BUYER}
    actions = {str(i): dict(a) for i in range(24)}
    doc = {"deals": {
        cleanup.HAMILTON: {"id": cleanup.HAMILTON, "street": "2229 Hamilton Ave", "stage": "UNDER_CONTRACT", "beds": 0,
                           "buyer_price": 0, "actions": actions, "shortlist": {"blast_attempted": [BUYER]}},
        cleanup.DUPLICATE: {"street": "Open title: 2229 Hamilton Ave", "beds": 0, "buyer_price": 0},
        "bad": {"street": "1043 Seymour Ave", "last_said": "It is currently in contract."},
        "live": {"street": "1043 Seymour Ave", "last_said": "It is currently in contract.", "contract_executed": True},
        "hunt": {"status": "BUYER_HUNT", "actions": {"old": dict(a, kind="metro_pitch", status="reserved"),
                  "new": dict(a, at=fresh), "other": dict(a, kind="terms"), "sent": dict(a, status="sent")}},
        "closed": {"stage": "DEAD", "contract_executed": True, "actions": {"a": a}},
        "other": {"stage": "INQUIRY", "actions": {"a": a}},
    }}
    path = deal_ledger.path()
    path.write_text(json.dumps(doc))
    before = path.read_bytes()
    assert not smoke._check_hamilton_canonical()[0] and not smoke._check_under_contract_stale_pitches(NOW)[0]
    plan = cleanup.cleanup(now=NOW)
    assert path.read_bytes() == before and plan[cleanup.HAMILTON]["expired"] == 24
    assert cleanup.cleanup(now=NOW, apply=True) == plan
    after = path.stat()
    assert cleanup.cleanup(now=NOW, apply=True) == {} and path.stat().st_ino == after.st_ino
    deals = deal_ledger.doc()["deals"]
    assert deals[cleanup.DUPLICATE]["stage"] == deals["bad"]["stage"] == "DEAD"
    assert deals[cleanup.HAMILTON]["shortlist"]["blast_attempted"] == []
    assert smoke._check_hamilton_canonical()[0] and smoke._check_under_contract_stale_pitches(NOW)[0]
    assert deals["hunt"]["actions"]["old"]["status"] == "expired"
    for key in ("new", "other", "sent"):
        assert deals["hunt"]["actions"][key] == doc["deals"]["hunt"]["actions"][key]
    for key in ("other", "closed", "live"):
        assert deals[key] == doc["deals"][key]


def test_unsafe_buyer_verdict_never_meets_threshold(tmp_path):
    path = tmp_path / "verified_buyers.json"
    buyers = json.loads(path.read_text())
    buyers["buyers"][1]["email_verdict"] = "UNSAFE"
    path.write_text(json.dumps(buyers))
    save()
    assert not execute()


def test_archived_signature_needs_matching_proof():
    save(stage="UNDER_CONTRACT")
    sender = "sign@dotloop.com"
    request = msg(sender, "Please sign: Purchase Agreement " + STREET)
    assert execute(messages=[request])
    other = msg(sender, "Completed: Inspection Amendment " + STREET, at=NOW.isoformat())
    assert not execute(NOW + timedelta(hours=1), [other])
    assert rows() == [("signature", "INACTIVE")]
    done = msg(sender, "Completed: Purchase Agreement " + STREET, at=NOW.isoformat())
    assert not execute(NOW + timedelta(hours=2), [done])
    assert rows() == [("signature", "DONE")]


def test_same_slot_and_delivery_failure_recovery():
    save()
    def refuse(subject, body):
        assert not execute()
        raise ConnectionRefusedError()
    with pytest.raises(ConnectionRefusedError):
        ceo.run(NOW, dry_run=False, messages=[], send=refuse)
    assert rows() == [("offer", "OPEN")]
    assert len(execute()) == 1
    assert not execute() and rows() == [("offer", "SENT")]


def test_ambiguous_delivery_is_not_retried_immediately():
    save()
    def lost_reply(subject, body):
        raise TimeoutError()
    with pytest.raises(TimeoutError):
        ceo.run(NOW, dry_run=False, messages=[], send=lost_reply)
    assert not execute()


def test_wire_requires_a_receipt_and_an_unrelated_message_is_not_completion():
    save(stage="UNDER_CONTRACT")
    request = msg("escrow@rresohio.com", STREET, "Your EMD is due tomorrow.")
    assert execute(messages=[request])
    reply = msg("escrow@rresohio.com", STREET, "EMD received", at=NOW.isoformat())
    assert not execute(NOW + timedelta(hours=1), [reply])
    assert rows() == [("wire", "DONE")]


def test_actual_mail_fetch_adapter_reads_only_relevant_messages():
    deal = save(stage="UNDER_CONTRACT", buyers={BUYER: {}})
    class FakeInbox:
        accounts = ["primary", "pool1"]
        def fetch(self, box, folder, days, *, relevant, exclude_own):
            assert folder == "inbox" and exclude_own
            assert not relevant(dict(sender="newsletter@example.test", subject="Housing news", bulk=True))
            assert relevant(dict(sender="noreply@dotloop.com", subject="Signature request", bulk=True))
            assert relevant(dict(sender=BUYER, subject="Re: details", bulk=False))
            return [msg(BUYER, STREET, "I can do $110,000")] if box == "pool1" else []
    messages = ceo.evidence.inbox({KEY: deal}, io=FakeInbox())
    assert len(messages) == 1
    assert "$110,000" in execute(messages=messages)[0][1]


def test_cloud_timer_guard_and_cron(monkeypatch):
    from apscheduler.schedulers.background import BackgroundScheduler
    from types import SimpleNamespace
    scheduler = BackgroundScheduler()
    autonomy_hooks.register_autonomy_jobs(scheduler, queue_store=None, executive_brief=lambda _: None,
                                          sms_gateway=SimpleNamespace(process_due_outbox=lambda: None))
    job = scheduler.get_job("ceo-actions")
    assert job.trigger.get_next_fire_time(None, NOW - timedelta(minutes=1)) == NOW
    assert job.trigger.get_next_fire_time(NOW, NOW) == NOW + timedelta(minutes=15)
    assert scheduler.get_job("ceo-actions-end").trigger.get_next_fire_time(None, NOW).hour == 20
    monkeypatch.setattr(autonomy_hooks.Path, "exists", lambda p: True)
    monkeypatch.setattr(autonomy_hooks.subprocess, "run", lambda *a, **kw: pytest.fail("Mac owns the queue"))
    ceo.scheduled(NOW)


def test_cleanup_refuses_mismatched_key_without_partial_write():
    path = deal_ledger.path()
    original = json.dumps({"deals": {cleanup.DUPLICATE: {"street": "Open title: 2229 Hamilton Ave"},
                                     cleanup.HAMILTON: {"street": STREET, "state": "OH"}}})
    path.write_text(original)
    with pytest.raises(ValueError):
        cleanup.cleanup(apply=True)
    assert path.read_text() == original


def test_explicit_text_request_only_and_summer_clock(tmp_path):
    summer = datetime(2026, 7, 6, 12, 30, tzinfo=timezone.utc)
    save(last_said="Please text me your offer.", last_seller_at=(summer - timedelta(hours=1)).isoformat())
    assert not execute(summer - timedelta(minutes=15))
    subject, body = execute(summer)[0]
    assert "2026-07-06" in subject and "Text Agent" in body and PHONE in body
    with sqlite3.connect(tmp_path / "sms_compliance.db") as db:
        db.execute("CREATE TABLE sms_history(id,phone,body,at,direction)")
        db.execute("INSERT INTO sms_history VALUES('1',?,?,?,'out')", (PHONE, "Offer on 560 Other St", summer.isoformat()))
    assert not execute(summer + timedelta(minutes=15))
    assert rows() == [("text", "SENT")]


def test_legal_account_renewal_requires_known_platform():
    actual = msg("notice@docusign.net", "Your account expires tomorrow")
    fake = msg("notice@docusign.attacker.test", "Your account expires tomorrow")
    assert not ceo.run(NOW, messages=[fake])
    assert "Renew the DocuSign account" in execute(messages=[actual])[0][1]


def test_manual_sent_offer_only_nudged_once_after_four_business_days(tmp_path):
    save(last_seller_at="2026-12-01T15:00:00+00:00", last_said="")
    path = tmp_path / "sent_mailbox_cache.json"
    subject = "Written offer and proof of funds — " + STREET
    records = [["2026-12-08T15:00:00+00:00", [AGENT], subject, "<offer>", []]]
    path.write_text(json.dumps({"primary": {"messages": records}}))
    assert "Follow up" in execute()[0][1]
    records.append([NOW.isoformat(), [AGENT], "Re: " + subject, "<nudge>", ["<offer>"]])
    path.write_text(json.dumps({"primary": {"messages": records}}))
    assert not execute(NOW + timedelta(days=1))
    assert rows() == [("nudge", "DONE")]


def test_go_filter_also_blocks_title_on_bad_spread_or_thin_metro(tmp_path):
    title = msg("officer@rresohio.com", STREET, "Please review the title commitment.")
    save(facts={"price_floor": 150000})
    assert not ceo.run(NOW, messages=[title])
    registry(tmp_path, 9)
    save(stage="UNDER_CONTRACT")
    assert not ceo.run(NOW, messages=[title])


def test_walkthrough_database_and_legacy_sms_completion(tmp_path, monkeypatch):
    save(stage="UNDER_CONTRACT", buyers={BUYER: {"phone": "+16145550123"}})
    sms = tmp_path / "sms"
    sms.mkdir()
    monkeypatch.setenv("SMS_STATE_DIR", str(sms))
    slot = (NOW + timedelta(days=2)).isoformat()
    with sqlite3.connect(sms / "walkthroughs.db") as db:
        db.execute("CREATE TABLE walkthroughs(deal_id,walker,slot,updated_at,status)")
        db.execute("INSERT INTO walkthroughs VALUES(?,?,?,?,'proposed')", (KEY, BUYER, slot, AT))
        assert not ceo.run(NOW, messages=[])
        db.execute("UPDATE walkthroughs SET status='walker_booked'")
    assert "Dec 16" in execute()[0][1]
    with sqlite3.connect(sms / "sms_compliance.db") as db:
        db.execute("CREATE TABLE sms_history(id,phone,body,at)")
        db.execute("INSERT INTO sms_history VALUES('1','+16145550123','Walkthrough confirmed',?)", (NOW.isoformat(),))
    assert not execute(NOW + timedelta(hours=1))
    assert rows() == [("booking", "DONE")]


def test_same_offer_from_ledger_and_email_is_one_task():
    save(stage="UNDER_CONTRACT", buyers={BUYER: {"committed_price": 105000, "replied_at": AT}})
    assert len(execute()) == 1
    message = msg(BUYER, STREET, "I can do $105,000", at=NOW.isoformat())
    assert not execute(NOW + timedelta(minutes=15), [message])
    assert rows() == [("bid", "SENT")]
