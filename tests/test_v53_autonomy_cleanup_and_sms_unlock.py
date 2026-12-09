from datetime import timedelta
from email.message import EmailMessage

import pytest

from engine import desk_alerts, deal_ledger, free_lead_sourcing, photo_packer
from test_ai_negotiator import MON_10, ai, pending, run, setup
from test_auto_negotiator import FakeIO, hub, inb, seed


def test_exact_subject_and_headers_beat_older_sender_record(hub):
    who = "buyer@example.test"
    seed(hub, to=who, street="Two live Indianapolis fixers", track="partner", mid="<old@x>")
    idx = hub.an.build_index(hub.na.load_state(), [])
    topic = "Indy 46201 Vacant Full Duplex — 2021 Roof/HVAC/Sewer"
    manual = (MON_10 - timedelta(hours=1), frozenset([who]), topic, "<manual@x>")
    hub.an._ingest_external_sent(idx, "pool3", [manual], set(), [])
    msg = inb(hub, "confirmed", sender=who, subject=f"Re: {topic}", in_reply_to="<manual@x>")
    assert idx.relate(msg)["message_id"] == "<manual@x>"
    assert not hub.an.sent_matches(msg, (MON_10, [who], "Two live Indianapolis fixers", "<other@x>"))
    other = inb(hub, "Thanks!", sender=who, subject="Re: College transcript", in_reply_to="<school@x>")
    assert idx.relate(other) is None
    subject_only = inb(hub, "yes", sender=who, subject="RE: Indy 46201 Vacant Full Duplex – 2021 Roof/HVAC/Sewer", in_reply_to="")
    assert idx.relate(subject_only)["message_id"] == "<manual@x>"


def test_manual_pitch_unlocks_only_the_named_deal_and_keeps_reply_headers(ai, monkeypatch):
    who, street = "buyer@example.test", "117 Orange Ave"
    title = "Indy 46201 Vacant Full Duplex — 2021 Roof/HVAC/Sewer"
    key = deal_ledger.upsert(street, "OH", MON_10, city="Columbus", zip="43201",
                             stage="FLOOR_CONFIRMED")
    deal_ledger.upsert("119 Orange Ave", "OH", MON_10, city="Columbus", zip="43201",
                        stage="FLOOR_CONFIRMED")
    seed(ai.hub, to=who, street="Two Columbus fixers", track="partner", mid="<old@x>")
    sent = inb(ai.hub, "It's 117 Orange Ave. Please confirm non-circumvention before we coordinate a walkthrough.",
               folder="sent", own=True, recipients=[who], sender="operator@example.com",
               subject=title, mid="<manual@x>", when=MON_10 - timedelta(hours=1), in_reply_to="")
    reply = inb(ai.hub, "Confirmed", sender=who, subject="Re: " + title, in_reply_to=sent.message_id)
    io = FakeIO(ai.hub, {("pool3", "inbox"): [reply]})
    io.thread_messages = lambda *_: [sent, reply]
    io.item = {}
    rec = {"to": who, "street": title, "subject": title, "state": "OH", "track": "partner",
           "account": "pool3", "manual_thread": True, "message_id": sent.message_id}
    monkeypatch.setattr(photo_packer, "build", lambda *a, **kw: [])
    ai.hub.an.set_llm_mode("priced_live")
    index = ai.hub.an.ThreadIndex()
    index.add(rec)
    st = ai.hub.an.load_state()
    scenario = ai.hub.an.classify(reply, state="OH", track="partner")
    assert ai.mod.handle(reply, rec, scenario, io=io, st=st, st_main=ai.hub.na.load_state(),
                         now=MON_10, rng=__import__("random").Random(1), queue=[], partners=[]) == "ai_scheduled"
    staged, = st["ai_pending"].values()
    assert staged["unlocked"] == [key] and street in staged["body"]
    assert "119 Orange Ave" not in staged["body"]
    ai.mod.send_due(MON_10 + timedelta(minutes=2), io=io, st=st, st_main=ai.hub.na.load_state(), idx=index, out={})
    (_, sent_mail), = io.sent
    assert sent_mail["Subject"] == "Re: " + title
    assert sent_mail["In-Reply-To"] == reply.message_id and sent.message_id in sent_mail["References"]
    assert street in sent_mail.get_content() and "walkthrough" in sent_mail.get_content()
    assert any(s.startswith("[HOT-DEAL-ACTION]") for s, _ in io.selfmail)


@pytest.mark.parametrize("reply", ["Lease ends 3-1-27. Tenants would like to stay if possible. Rent $1200",
                                  "Please send your best offer", "What's your phone number?"])
def test_seller_reply_advances_without_repeating_questions(ai, reply):
    ask = "Is the seller open to an as-is cash offer?"
    _, io = setup(ai, reply, item={"arv": None, "rehab_all_in": None, "ask": 90_000})
    inbound = io.mail[("pool3", "inbox")][0]
    prior = inb(ai.hub, ask, folder="sent", own=True, when=MON_10 - timedelta(hours=3))
    yes = inb(ai.hub, "Yes. See previous email replies. Rent $1200 a month.", when=MON_10 - timedelta(hours=2))
    io.thread_messages = lambda *_: [prior, yes, inbound]
    ai.hub.an.set_llm_mode("priced_live")
    assert run(ai, io).get("ai_scheduled") == 1
    row, = pending(ai).values()
    assert ask not in row["body"]
    if "phone" in reply:
        assert "513-445-8899" in row["body"] and row["allow_phone"]
    else:
        assert row["numbers"] and "non-binding" in row["body"].lower()


def test_distinct_questions_cover_paraphrase_and_known_buy_box(ai):
    history = [{"from": "operator", "text": "Would the seller consider a cash offer?"}]
    body = "Hi Pat,\n\nIs the seller open to as-is cash? Which market should I look in for you? Is the home occupied? I can review the terms."
    assert ai.mod.distinct_questions(body, history, {"buy_box": "Columbus", "occupancy": "vacant"}).split() == [
        "Hi", "Pat,", "I", "can", "review", "the", "terms."
    ]


def test_cold_copy_only_asks_about_estate_when_grounded():
    lead = {"agent_name": "Pat Agent", "street": "117 Orange Ave", "state": "OH"}
    assert "Is it vacant or tenant-occupied?" in free_lead_sourcing.touch1_listing_body(lead)
    assert "probate" not in free_lead_sourcing.touch1_listing_body(lead).lower()
    assert "probate" in free_lead_sourcing.touch1_listing_body(dict(lead, description="Probate sale")).lower()


def test_alert_routing_emails_only_qualified_tags_and_daily_digest(hub, monkeypatch, tmp_path):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(hub.na, "load_accounts", lambda: [])
    mail = []
    monkeypatch.setattr(hub.na, "send_smtp", lambda message, **kw: mail.append(message["Subject"]))
    for tag in ("DEAL-REPLY", "PARTNER-REPLY", "CALL-NOW", "REVIEW", "TELNYX_10DLC_APPROVED", "AI-DIGEST"):
        hub.na.mail_self(f"[{tag}] Example", "A status update.")
    assert not mail
    for tag in ("APPROVE-CONTRACT", "HOT-DEAL-ACTION", "SYSTEM-CRITICAL", "AUTOPILOT-DAILY"):
        hub.na.mail_self(f"[{tag}] Example", "Actionable details.")
    assert mail == [f"[{tag}] Example" for tag in ("APPROVE-CONTRACT", "HOT-DEAL-ACTION", "SYSTEM-CRITICAL", "AUTOPILOT-DAILY")]


def test_purge_moves_only_business_primary_drafts_and_all_pool_drafts(hub, monkeypatch):
    def draft(subject, body):
        m = EmailMessage()
        m["Subject"], m["From"], m["To"] = subject, "operator@example.com", "anyone@example.com"
        m.set_content(body)
        return m.as_bytes()
    records = {b"1": draft("College syllabus", "Can you send me the reading list?"),
               b"2": draft("Draft-rewrite: Purchase offer", "Khatri Acquisitions"),
               b"3": draft("Birthday", "If you'd rather have cake, let me know.")}
    moves = []

    class Imap:
        def select(self, folder, readonly=False):
            return "OK", []
        def uid(self, command, *args):
            if command == "SEARCH":
                return "OK", [b"1 2 3"]
            if command == "FETCH":
                return "OK", [(b"meta", records[args[0]])]
            moves.append(args[0])
            return "OK", []
        def logout(self):
            pass

    io = FakeIO(hub)
    io.na = hub.na
    monkeypatch.setattr(hub.na, "imap_connect", lambda *_: (Imap(), "operator@example.com"))
    monkeypatch.setattr(hub.na, "_special_folder", lambda _conn, _flag, default: default)
    idx = hub.an.ThreadIndex()
    primary = hub.mh.purge_mailbox(io, "primary", idx)
    assert primary["deleted"] == 1 and primary["preserved"] == 2 and moves == [b"2"]
    assert hub.mh.purge_mailbox(io, "pool1", idx)["deleted"] == 3
    assert moves[1:] == [b"1", b"2", b"3"]
    assert not hasattr(hub.an.GmailIO, "append_draft")


def test_thirty_day_sweep_audits_every_mailbox_and_ignores_personal_drafts(ai, monkeypatch):
    import random

    class SweepIO(FakeIO):
        def fetch(self, *args, cursor=None, **kwargs):
            return super().fetch(*args, **kwargs)

    io = SweepIO(ai.hub)
    io.pending_cursors = {}
    io.accounts = {name: ai.hub.na.Account(name, f"{name}@example.com", "fake", name == "primary")
                   for name in ai.hub.mh.FLEET_MAILBOXES}
    old = MON_10 - timedelta(days=25)
    person = "agent@broker.example.test"
    title = "Walkthrough for 42 Crown St, Cleveland, OH 44106"
    original = inb(ai.hub, "Can you share the walkthrough window for 42 Crown St?", folder="sent", own=True,
                   mailbox="pool10", subject=title, sender=io.account("pool10").user,
                   recipients=[person], mid="<original@x>", when=old-timedelta(hours=1), in_reply_to="")
    reply = inb(ai.hub, "Friday at 2:30 PM walkthrough works", mailbox="pool10", subject="Re: " + title,
                 sender=person, in_reply_to=original.message_id, when=old)
    personal = inb(ai.hub, "Confirmed", subject="Re: School transcript", sender="school@example.edu",
                    mailbox="primary", in_reply_to="<personal@x>", when=old)
    io.mail = {("pool10", "inbox"): [reply], ("primary", "inbox"): [personal]}
    io.sent_msgs = {"pool10": [(original.date, [person], title, original.message_id)],
                    "primary": [(original.date, [personal.sender], personal.subject, "<personal@x>")]}
    io.thread_messages = lambda _box, m: [original, m] if m.mailbox == "pool10" else [m]
    monkeypatch.setattr(ai.hub.na, "now_et", lambda: MON_10)
    monkeypatch.setattr(ai.mod, "DELAY_MINUTES", (0, 0))
    out = ai.hub.an.run_once(MON_10, io=io, st_main=ai.hub.na.load_state(), queue=[], days=30, sweep=True,
                            rng=random.Random(0))
    assert len(out["mailboxes"]) == 11
    assert out["mailboxes"]["pool10"]["caught_up"] == 1
    assert out["mailboxes"]["primary"]["caught_up"] == 0
    assert all(row["actionable_waiting"] == 0 and row["errors"] == 0 for row in out["mailboxes"].values())
    assert [box for box, _ in io.sent] == ["pool10"]


from test_v52_autonomous_sms import live  # noqa: E402,F401


def test_sms_status_counts_documented_non_web_permission_and_active_policy(live, monkeypatch):
    from engine import sms_negotiator, sms_transport
    from engine.sms_gateway import OPT_OUT_TEXT, SMSContact
    from test_v52_autonomous_sms import NOW, SELLER, BUYER

    monkeypatch.setattr(sms_negotiator.brain, "registry", lambda: [])
    listing = {"street": "117 Orange Ave", "city": "Cleveland", "state": "OH", "zip": "44106",
               "agent_name": "Pat Agent", "agent_phone": SELLER, "price_cut": True}
    free_lead_sourcing.refill_sms_pool(NOW, listings=[listing, {**listing, "agent_phone": BUYER, "state": "PA"}])
    assert sms_transport.status(NOW)["eligible"] == 0
    live.gateway.ledger.upsert_contact(SMSContact(SELLER, "America/New_York", True, "documented business call"))
    live.gateway.ledger.upsert_contact(SMSContact(BUYER, "America/New_York", True, "documented business call"))
    before = sms_transport.status(NOW)
    assert before["eligible"] == before["pending"] == 1
    assert sms_transport._live_tick(NOW, live.gateway, 25)["sent"] == 1
    assert live.sent[-1]["text"].count(OPT_OUT_TEXT) == 0               # v5.9: no STOP notice on any text
    assert sms_transport.status(NOW)["desk_sms_accepted"] == 1
    assert live.inbound("STOP")["action"] == "stop"
    assert live.gateway.ledger.is_suppressed(SELLER) and len(live.sent) == 1
