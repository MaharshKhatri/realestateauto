"""v6.6 Part A/B: one person across 11 mailboxes, Telnyx and Google Voice, and the gate wired into every send path."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from engine import conversation as cv

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

T0 = datetime(2026, 12, 4, 15, tzinfo=timezone.utc)
AGENT = "pat.example@gmail.com"
ST = "14 Example St"


def test_gmail_dots_and_plus_tags_are_one_person():
    assert cv.contact_key("Pat.Example+deals@Gmail.com") == cv.contact_key("patexample@gmail.com")
    cv.record("Pat.Example+deals@gmail.com", channel="email", direction="out", kind="touch1", text="Hi Pat", ts=T0, mailbox="pool1")
    assert cv.person_id("patexample@gmail.com") == cv.person_id("pat.example@gmail.com")


def test_a_phone_links_email_and_text_into_one_person():
    cv.link(AGENT, "+1 (614) 555-0142")
    assert cv.person_id("6145550142") == cv.person_id(AGENT)


def test_an_office_line_shared_by_two_agents_never_merges_them():
    cv.link(AGENT, "614-555-0100")
    cv.link("lee.sample@example.com", "614-555-0100")
    assert cv.person_id(AGENT) != cv.person_id("lee.sample@example.com")


def test_the_sticky_owner_mailbox_is_the_first_that_wrote():
    cv.outbound_email(AGENT, "Hi Pat, is 14 Example St still available?", kind="touch1", mailbox="pool4", street=ST, now=T0, message_id="<a@x>")
    cv.outbound_email(AGENT, "Hi Pat, one more", kind="touch2", mailbox="pool9", street=ST, now=T0 + timedelta(days=3), message_id="<b@x>")
    assert cv.owner_mailbox(AGENT) == "pool4"
    d = cv.may_send(AGENT, "email", "reply", "Hi Pat, thanks.", ST, T0 + timedelta(days=4), mailbox="pool9", healthy_mailboxes=["pool4", "pool9"])
    assert not d and d.reason == "not_owner_mailbox:pool4"
    # the owner is braked: another mailbox may answer
    assert cv.may_send(AGENT, "email", "auto", "Hi Pat, thanks.", ST, T0 + timedelta(days=4), mailbox="pool9", healthy_mailboxes=["pool9"]).ok


def test_choose_mailbox_prefers_the_persons_owner(monkeypatch):
    import national_autopilot as na
    cv.outbound_email(AGENT, "Hi Pat", kind="touch1", mailbox="pool2", street=ST, now=T0, message_id="<c@x>")
    accts = [SimpleNamespace(id=i, primary=i == "primary", partner_first=False) for i in ("primary", "pool1", "pool2")]
    used = {a.id: 0 for a in accts}
    caps = {a.id: 20 for a in accts}
    pick = na.choose_mailbox("deal", accts, used, caps, {a.id: 0 for a in accts}, to=AGENT)
    assert pick.id == "pool2"
    assert na.choose_mailbox("deal", accts, used, caps, {a.id: 0 for a in accts}, to="new.person@example.com").id == "primary"


def test_touch2_is_blocked_by_a_text_reply_after_the_email():
    rec = {"to": AGENT, "street": ST, "timestamp": T0.isoformat(), "agent_phone": "614-555-0142"}
    cv.outbound_email(AGENT, "Hi Pat, is 14 Example St still available?", kind="touch1", mailbox="pool1", street=ST, now=T0, message_id="<d@x>",
                      phone="614-555-0142")
    assert cv.touch2_block(rec, T0 + timedelta(hours=73)) == ""
    cv.sms_event("6145550142", "Yes still available", direction="in", now=T0 + timedelta(hours=10), message_id="sms-1")
    assert cv.touch2_block(rec, T0 + timedelta(hours=73)).startswith("they replied (sms")


def test_a_voice_text_counts_as_their_reply():
    rec = {"to": AGENT, "street": ST, "timestamp": T0.isoformat()}
    cv.outbound_email(AGENT, "Hi Pat, is 14 Example St still available?", kind="touch1", mailbox="pool1", street=ST, now=T0, message_id="<e@x>")
    cv.record("614-555-0199", channel="gv", direction="in", text="Got your email, it's pending", message_id="gv-1",
              ts=T0 + timedelta(hours=5), street=ST, link_to=[AGENT])
    assert "gv" in cv.touch2_block(rec, T0 + timedelta(hours=73))


def test_item_kind_maps_the_sender_queue():
    assert cv.item_kind({"track": "partner"}) == "partner_note"
    assert cv.item_kind({"kind": "touch2"}) == "touch2"
    assert cv.item_kind({"subject": "Re: 14 Example St"}) == "auto"
    assert cv.item_kind({"subject": "14 Example St"}) == "touch1"


def test_send_item_waits_when_the_gate_refuses(monkeypatch):
    import national_autopilot as na
    cv.outbound_email(AGENT, "Hi Pat, is 14 Example St still available?", kind="touch1", mailbox="primary", street=ST, now=T0, message_id="<f@x>")
    cv.record(AGENT, channel="email", direction="in", text="Stop wasting my time.", ts=T0 + timedelta(hours=2), mailbox="primary",
              message_id="<g@y>")
    item = {"id": "X1", "to": AGENT, "street": ST, "street_key": "14 example st", "subject": "14 Example St", "state": "OH",
            "body": "Hi Pat,\n\nIs 14 Example St still available?"}
    acct = SimpleNamespace(id="primary", user="me@example.com", primary=True, partner_first=False, optics=False)
    monkeypatch.setattr(na, "load_accounts", lambda: [acct])
    monkeypatch.setattr(na, "pause_active", lambda *a, **k: None)
    res = na.send_item(item, {"skipped": {}, "sends": []}, T0 + timedelta(days=1), account=acct)
    assert res["action"] == "wait" and res["why"].startswith("conversation: annoyed")


def test_the_health_audit_fails_on_an_unmapped_send_site():
    import pipeline_health_audit as audit
    status, evidence = audit.check_conversation_gate()
    assert status == audit.PASS, evidence

    def fake(rel):
        if rel == "engine/new_blaster.py":
            return "def blast(na, msg):\n    na.send_smtp(msg)\n"
        return audit._read_source(rel)
    status, evidence = audit.check_conversation_gate(read=fake, files=["engine/new_blaster.py"])
    assert status == audit.FAIL and "engine/new_blaster.py::blast" in evidence


def test_the_health_audit_fails_when_a_gate_is_removed():
    import pipeline_health_audit as audit

    def fake(rel):
        text = audit._read_source(rel)
        if rel == "engine/desk_dispatch.py":
            return text.replace("conversation.may_send(", "conversation.nothing(")
        return text
    status, evidence = audit.check_conversation_gate(read=fake, files=[])
    assert status == audit.FAIL and "desk_dispatch.py::dispatch no longer calls conversation may_send" in evidence
