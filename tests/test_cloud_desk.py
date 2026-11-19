"""The desk without the Mac (2026-11-03): GitHub Actions runs it; the Mac hands its database over through Gmail,
sealed so only the cloud can open it, then goes idle. Nothing here touches the real Gmail."""
from __future__ import annotations

import io
import json
import sqlite3
import tarfile
from datetime import datetime, timezone
from email import policy

import pytest
from sqlalchemy import select
from cryptography.exceptions import InvalidTag

from engine import cloud_desk as cd
from engine import gmail_autopilot as gm
from tests.test_gmail_autopilot import FakeIMAP

KEY = "x" * 24 + "cloud-desk-test-key"
ME = "jordan@example.test"


def _ns(r):
    """A note result without the per-item status list (its own tests check that)."""
    return {k: v for k, v in r.items() if k != "item_status"}



class Courier:
    """SMTP that delivers to the account's own Sent folder, which the fake IMAP then serves."""

    def __init__(self):
        self.store: dict[int, bytes] = {}

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, user, pw):
        pass

    def send_message(self, msg):
        self.store[len(self.store) + 1] = msg.as_bytes(policy=policy.SMTP)


@pytest.fixture()
def courier(monkeypatch):
    c = Courier()
    gm.set_imap_factory(lambda: FakeIMAP(c.store))
    monkeypatch.setenv("SMTP_USER", ME)
    monkeypatch.setenv("SMTP_APP_PASSWORD", "abcdefghijklmnop")
    monkeypatch.setenv("DESK_KEY", KEY)
    monkeypatch.setattr(gm, "credentials", lambda: (ME, "abcdefghijklmnop"))
    yield c
    gm.set_imap_factory(None)


def _root(tmp_path, rows=3):
    root = tmp_path / "mac"
    (root / "config").mkdir(parents=True)
    con = sqlite3.connect(root / "wholesaling.db")
    con.execute("create table t (x)")
    con.executemany("insert into t values (?)", [(i,) for i in range(rows)])
    con.commit()
    con.close()
    (root / "config" / "settings.local.yaml").write_text("operator:\n  name: Jordan Operator\n")
    (root / "config" / "token.json").write_text('{"token": "t"}')
    return root


def test_only_the_cloud_can_open_what_the_mac_seals():
    sealed = cd.seal(b"the whole desk", cd.public_hex(KEY))
    assert cd.unseal(sealed, KEY) == b"the whole desk"
    with pytest.raises(InvalidTag):
        cd.unseal(sealed, "another-key-entirely-123")
    assert cd.unlock(cd.lock(b"state", KEY), KEY) == b"state"
    with pytest.raises(InvalidTag):
        cd.unlock(cd.lock(b"state", KEY), "another-key-entirely-123")


def test_a_bundle_carries_the_database_and_config_and_nothing_else(tmp_path):
    root = _root(tmp_path, rows=5)
    data = cd.make_bundle(root)
    dest = tmp_path / "cloud"
    assert sorted(cd.apply_bundle(data, dest)) == ["config/settings.local.yaml", "config/token.json", "wholesaling.db"]
    assert sqlite3.connect(dest / "wholesaling.db").execute("select count(*) from t").fetchone()[0] == 5
    evil = io.BytesIO()
    with tarfile.open(fileobj=evil, mode="w:xz") as tar:
        for name in ("../escape.txt", ".env", "config/token.json"):
            info = tarfile.TarInfo(name)
            info.size = 3
            tar.addfile(info, io.BytesIO(b"bad"))
    assert cd.apply_bundle(evil.getvalue(), dest) == ["config/token.json"]
    assert not (tmp_path / "escape.txt").exists() and not (dest / ".env").exists()


def test_a_config_bundle_from_the_mac_keeps_the_phone_the_desk_was_told(tmp_path):
    """2026-11-06: the Mac's calendar re-connect mailed its own settings.local.yaml with the old phone, and every
    call script went back to it. Operator details set on the desk from a chat note survive; the rest is the Mac's."""
    import yaml
    desk = tmp_path / "desk"
    (desk / "config").mkdir(parents=True)
    (desk / "config" / "settings.local.yaml").write_text(
        "operator:\n  name: Jordan Operator\n  phone: (908) 555-0100\ncalendar:\n  account: old@example.com\n"
        "cloud_desk:\n  operator_keys: [phone]\n")
    mac = tmp_path / "mac"
    (mac / "config").mkdir(parents=True)
    (mac / "config" / "settings.local.yaml").write_text(
        "operator:\n  name: Jordan Operator\n  phone: (732) 555-0199\n  company_name: Sample Homes\n"
        "calendar:\n  account: new@example.com\n")
    (mac / "config" / "token.json").write_text('{"token": "t"}')
    cd.apply_bundle(cd.make_bundle(mac, db=False), desk, db=False)
    got = yaml.safe_load((desk / "config" / "settings.local.yaml").read_text())
    assert got["operator"]["phone"] == "(908) 555-0100"                  # the desk's own change stays
    assert got["operator"]["company_name"] == "Sample Homes"             # everything else comes from the Mac
    assert got["calendar"]["account"] == "new@example.com"
    assert got["cloud_desk"]["operator_keys"] == ["phone"]
    plain = tmp_path / "plain"                                            # nothing set on the desk: the Mac's file
    (plain / "config").mkdir(parents=True)
    (plain / "config" / "settings.local.yaml").write_text("operator:\n  phone: (908) 555-0100\n")
    cd.apply_bundle(cd.make_bundle(mac, db=False), plain, db=False)
    assert "(732) 555-0199" in (plain / "config" / "settings.local.yaml").read_text()


def test_set_operator_remembers_which_details_the_desk_owns(tmp_path, monkeypatch):
    import yaml
    from core import config
    from engine import operator_setup
    local = tmp_path / "settings.local.yaml"
    monkeypatch.setattr(operator_setup, "LOCAL_SETTINGS", local)
    assert cd.set_operator({"phone": "908-555-0100"}) == {"phone": "(908) 555-0100"}
    cd.set_operator({"company_name": "Sample Homes"})
    got = yaml.safe_load(local.read_text())
    assert got["operator"]["phone"] == "(908) 555-0100"
    assert got["cloud_desk"]["operator_keys"] == ["company_name", "phone"]
    config.reload_settings()


def test_gmail_carries_a_bundle_in_parts_and_checks_it(courier, monkeypatch):
    monkeypatch.setattr(cd, "PART_BYTES", 1000)
    blob = bytes(range(256)) * 13
    n = cd.send_bundle(ME, "pw", blob, "db", now=datetime(2026, 11, 3, 15, 0), smtp_factory=courier)
    assert n == 4 and len(courier.store) == 4
    assert cd.latest_bundle(ME, "pw", "db") == ("20261103T150000", blob)
    assert cd.latest_bundle(ME, "pw", "config") is None
    del courier.store[3]                                         # a part never arrived: that set is skipped
    assert cd.latest_bundle(ME, "pw", "db") is None


def test_the_mac_hands_off_once_the_cloud_is_ready_then_stays_idle(courier, tmp_path):
    root = _root(tmp_path)
    assert cd.mac_handoff(root=root, smtp_factory=courier)["state"] == "local"      # cloud not set up yet
    cd.post_ready(ME, "pw", KEY, smtp_factory=courier)
    assert cd.ready_key(ME, "pw") == cd.public_hex(KEY)
    h = cd.mac_handoff(root=root, smtp_factory=courier, now=datetime(2026, 11, 3, 16, 0))
    assert h["state"] == "handed_off" and (root / "data" / "runtime_cloud.json").exists()
    stamp, sealed = cd.latest_bundle(ME, "pw", "db")
    assert "wholesaling.db" in cd.apply_bundle(cd.unseal(sealed, KEY), tmp_path / "check")
    assert cd.mac_handoff(root=root, smtp_factory=courier) == {"state": "idle"}
    import os
    t = root / "config" / "token.json"
    os.utime(t, (t.stat().st_mtime + 60, t.stat().st_mtime + 60))           # a new calendar sign-in on the Mac
    assert cd.mac_handoff(root=root, smtp_factory=courier, now=datetime(2026, 11, 4, 9, 0))["sent"] == "config"
    assert cd.latest_bundle(ME, "pw", "config")[0] == "20261104T090000"


def test_the_cloud_waits_for_the_handoff_then_runs_from_its_own_encrypted_state(courier, tmp_path, monkeypatch):
    import db.database as database
    cloud = tmp_path / "cloud"
    cloud.mkdir()
    monkeypatch.setenv("WHOLESALING_DATABASE_URL", f"sqlite:///{cloud / 'wholesaling.db'}")
    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(database, "_SessionFactory", None)
    monkeypatch.setattr(cd, "_reload", lambda root: None)
    ran = []
    monkeypatch.setattr(cd, "_work", lambda task, **kw: ran.append(task) or {"sent": 0})
    assert cd.cloud_run(root=cloud, smtp_factory=courier) == {"state": "waiting_for_handoff", "ready_posted": True}
    assert cd.cloud_run(root=cloud, smtp_factory=courier) == {"state": "waiting_for_handoff"}       # asks once
    mac = _root(tmp_path)
    cd.mac_handoff(root=mac, smtp_factory=courier)
    r = cd.cloud_run(root=cloud, smtp_factory=courier)
    assert r["state"] == "ok" and r["restored"] and ran == ["run"]
    assert (cloud / "data" / "cloud" / "state.enc").exists()
    assert b"Jordan Operator" not in (cloud / "data" / "cloud" / "state.enc").read_bytes()     # encrypted at rest
    # The next run on a fresh runner: only the cached state.enc, no bundle needed.
    for p in (cloud / "wholesaling.db", cloud / "config" / "settings.local.yaml"):
        p.unlink()
    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(database, "_SessionFactory", None)
    monkeypatch.setattr(cd, "latest_bundle", lambda user, pw, kind, **kw: None)
    r = cd.cloud_run(root=cloud, smtp_factory=courier)
    assert r["state"] == "ok" and "restored" not in r and (cloud / "config" / "settings.local.yaml").exists()
    assert sqlite3.connect(cloud / "wholesaling.db").execute("select count(*) from t").fetchone()[0] == 3


def test_a_gmail_drop_while_looking_for_a_config_bundle_doesnt_fail_the_run(courier, tmp_path, monkeypatch):
    """2026-11-05: three runs failed with TimeoutError / IMAP "abort" in the config-bundle check before any work."""
    import imaplib
    import db.database as database
    cloud = tmp_path / "cloud"
    cloud.mkdir()
    monkeypatch.setenv("WHOLESALING_DATABASE_URL", f"sqlite:///{cloud / 'wholesaling.db'}")
    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(database, "_SessionFactory", None)
    monkeypatch.setattr(cd, "_reload", lambda root: None)
    ran = []
    monkeypatch.setattr(cd, "_work", lambda task, **kw: ran.append(task) or {"sent": 0})
    cd.cloud_run(root=cloud, smtp_factory=courier)                     # posts "ready"
    cd.mac_handoff(root=_root(tmp_path), smtp_factory=courier)
    real = cd.latest_bundle

    def flaky(user, pw, kind, **kw):
        if kind == "config":
            raise imaplib.IMAP4.abort("socket error: EOF")
        return real(user, pw, kind, **kw)
    monkeypatch.setattr(cd, "latest_bundle", flaky)
    r = cd.cloud_run(root=cloud, smtp_factory=courier)
    assert r["state"] == "ok" and r["config_check"] == "abort" and ran == ["run"]


def test_calendar_errors_reach_the_public_log_as_safe_codes():
    assert cd.calendar_code("Google is busy (403); queued for the next sync") == "busy-403"
    assert cd.calendar_code("can't reach Google (TimeoutError); queued for the next sync") == "offline-TimeoutError"
    assert cd.calendar_code("Google sign-in expired or was revoked: run python manage.py setup-calendar") == "auth"
    assert cd.calendar_code("Google said 400: <event body with a street>") == "error-400"


def test_without_its_secrets_the_cloud_desk_does_nothing(monkeypatch, tmp_path):
    monkeypatch.delenv("DESK_KEY", raising=False)
    assert cd.cloud_run(root=tmp_path) == {"state": "not_configured"}


def test_after_a_call_claude_can_send_the_offer_or_close_the_reply_with_ids_only(db, monkeypatch, tmp_path):
    """The cloud chat reaches the desk only through the public workflow inputs: a lead # ("send the offer") or a reply #
    ("handled on a call"). No price travels, so the offer is the desk's own, under the walk-away."""
    from db.models import InboundReply
    from engine import autopilot
    from tests.factories import make_lead
    lead = make_lead(db)
    row = InboundReply(message_id="<r1@example.test>", lead_id=lead.id, status="needs_approval")
    db.add(row)
    db.commit()
    sent = []
    monkeypatch.setattr(autopilot, "send", lambda s, lead_id, channel, **kw: sent.append((lead_id, channel)) or
                        {"kind": "touch2", "touch": 2, "to": "agent@example.test"})
    early = datetime(2026, 11, 3, 7, 0)                        # before the inbox hours: only the task itself runs
    kw = dict(now=early, smtp_factory=None, user=ME, pw="p", desk_key=KEY, root=tmp_path)
    assert cd._work("offer", approve_id=None, lead_id=lead.id, **kw)["offer_sent"] == 1
    assert sent == [(lead.id, "smtp")]
    assert cd._work("dismiss", approve_id=row.id, **kw)["dismissed"] == 1
    db.refresh(row)
    assert row.status == "dismissed" and row.note == "handled on a call"
    assert cd._work("dismiss", approve_id=row.id, **kw)["dismiss_error"] == "ApprovalError"     # only once


def test_a_new_calendar_sign_in_on_the_mac_goes_to_the_cloud_at_once_asking_for_a_new_password_if_needed(monkeypatch):
    """2026-11-03: the Mac's Gmail app password had been pasted into a chat and had to be revoked, so the hand-over of
    the next calendar sign-in can't count on it: setup-calendar asks for a new one, then hands the sign-in over."""
    import manage
    calls = iter([RuntimeError("535 bad credentials"), {"state": "idle", "sent": "config"}])

    def handoff():
        r = next(calls)
        if isinstance(r, Exception):
            raise r
        return r
    asked = []
    monkeypatch.setattr(cd, "mac_handoff", handoff)
    monkeypatch.setattr(gm, "test_connection", lambda **kw: {"ok": False, "smtp": {"ok": False}, "imap": {"ok": False}})
    monkeypatch.setattr(manage, "cmd_set_gmail", lambda args: asked.append(args))
    manage._hand_calendar_to_cloud()
    assert len(asked) == 1


def test_a_sealed_note_from_the_chat_logs_the_calls_and_sends_the_replies(db, monkeypatch):
    """2026-11-03: the operator reports calls in the cloud chat ("Carlo picked up: seller needs 497 net...").
    Claude seals a note to the desk's public key; only the desk opens it; replies go through send_custom_reply and
    calls through crm.log_call, whose follow-up becomes the next call on the calendar."""
    from db.models import Interaction
    from engine import gcal_sync
    from tests.factories import add_contact, make_lead
    from db.models import ContactType
    lead = make_lead(db, sheriff_days=None, stale_listing=True)
    add_contact(db, lead, contact_type=ContactType.LISTING_AGENT, name="PAT AGENT", phone="9735550100",
                email="pat@brokerage.example")
    db.commit()
    sent = []
    monkeypatch.setattr(gm, "send_custom_reply", lambda s, lead_id, text, **kw: sent.append((lead_id, text, kw)))
    note = cd.seal_note([{"lead": lead.id, "reply": "Hi Pat, thanks for the call.", "call": "SPOKE_WARM_FOLLOWUP",
                          "notes": "seller needs about 497K net; tank sweep clean", "followup_at": "2026-12-03T11:00"},
                         {"lead": 999999, "call": "NO_ANSWER"}], cd.public_hex(KEY))
    assert "seller" not in note                                       # ciphertext only
    r = cd.apply_note(note, KEY)
    assert _ns(r) == {"note_done": 1, "note_errors": "ValueError"}
    assert sent[0][0] == lead.id and sent[0][2]["allow_over_walkaway"] is False
    db.expire_all()
    call = db.scalars(select(Interaction).where(Interaction.lead_id == lead.id, Interaction.channel == "call")).one()
    assert call.outcome == "SPOKE_WARM_FOLLOWUP" and call.next_followup_at == datetime(2026, 12, 3, 11, 0)
    [ev] = gcal_sync.followup_events(db, db.get(type(lead), lead.id), datetime(2026, 11, 3, 18, 0))
    assert ev.body["summary"].startswith("📞 Call Pat Agent back about") and "497K net" in ev.body["description"]
    assert "Optional call" not in ev.body["description"] and "voicemail" in ev.body["description"]
    assert _ns(cd.apply_note("not a note", KEY)) == {"note_error": "unreadable"}


def test_new_pricing_rules_reprice_every_valuation_once_before_anything_is_sent(db, monkeypatch, tmp_path):
    """2026-11-03: stored valuations carried the old fees and rehab tiers. The first run on new rules re-prices them all."""
    from engine import offer_math
    from tests.factories import make_lead
    make_lead(db, stale_listing=True)
    db.commit()
    early = datetime(2026, 11, 3, 7, 0)                        # before the inbox hours: no Gmail
    kw = dict(now=early, smtp_factory=None, user=ME, pw="p", desk_key=KEY, root=tmp_path)
    first = cd._work("run", approve_id=None, **kw)
    assert first["repriced"] >= 1 and first["reprice_errors"] == 0
    assert "repriced" not in cd._work("run", approve_id=None, **kw)                   # once per rules version
    monkeypatch.setattr(offer_math, "PRICING_VERSION", "next")
    assert cd._work("run", approve_id=None, **kw)["repriced"] >= 1
    assert cd._work("recalibrate", approve_id=None, **kw)["repriced"] >= 1           # on demand (workflow task)


def test_a_cell_number_heard_on_a_call_goes_on_the_agents_card(db, monkeypatch):
    """2026-11-04: Lou's office said he wasn't in and gave his cell; the next call should dial the cell."""
    from tests.factories import add_contact, make_lead
    lead = make_lead(db, sheriff_days=None, stale_listing=True)
    add_contact(db, lead, contact_type="LISTING_AGENT", name="Lou Agent", phone="7325550100", company="Sample Realty")
    db.commit()
    key = "k" * 32
    note = cd.seal_note([{"lead": lead.id, "agent_phone": "(732) 555-0177", "call": "NO_ANSWER",
                          "notes": "office gave his cell"}], cd.public_hex(key))
    assert cd.apply_note(note, key)["note_done"] == 1
    db.expire_all()
    cell = [c for c in lead.contacts if c.phone == "7325550177"]
    assert cell and cell[0].phone_type == "wireless" and cell[0].name == "Lou Agent" and cell[0].company == "Sample Realty"
    from engine import call_sheet as cs
    assert cs.agent_line(db, lead)[0] == "(732) 555-0177"                      # the sheet dials the cell first


def test_the_office_names_the_real_listing_agent(db, monkeypatch):
    """2026-11-04: the brokerage office said Patricia handles 1802 Clinton St and gave her number."""
    from tests.factories import add_contact, make_lead
    lead = make_lead(db, sheriff_days=None, stale_listing=True)
    add_contact(db, lead, contact_type="LISTING_AGENT", name="Premier", phone="9085550100", email="office@b.test")
    db.commit()
    key = "k" * 32
    note = cd.seal_note([{"lead": lead.id, "agent_phone": "908-555-0178", "agent_name": "Patricia Agent"}],
                        cd.public_hex(key))
    assert cd.apply_note(note, key)["note_done"] == 1
    db.expire_all()
    new = [c for c in lead.contacts if c.phone == "9085550178"]
    assert new and new[0].name == "Patricia Agent" and new[0].email is None
    assert any(c.name == "Premier" and c.phone == "9085550100" for c in lead.contacts)     # the office card stays


def test_a_note_saves_the_agents_direct_line_and_keeps_her_cell_on_the_lead(db):
    """2026-11-15 (229 Greenbrook Rd): the direct line goes on the agent's card, the cell in the lead's notes, and
    nothing is sent (no reply, no call in the item)."""
    from tests.factories import add_contact, make_lead
    lead = make_lead(db, sheriff_days=None, stale_listing=True)
    add_contact(db, lead, contact_type="LISTING_AGENT", name="Sam Agent", email="sam@b.test")
    db.commit()
    key = "k" * 32
    note = cd.seal_note([{"lead": lead.id, "agent_phone": "(732) 555-0103",
                          "notes": "Listing agent cell (848) 555-0104; direct line (732) 555-0103"}], cd.public_hex(key))
    out = cd.apply_note(note, key)
    assert out["note_done"] == 1 and not out.get("note_sent")
    db.expire_all()
    assert any(c.phone == "7325550103" and c.contact_type == "LISTING_AGENT" for c in lead.contacts)
    assert "(848) 555-0104" in (db.get(type(lead), lead.id).notes or "")


def test_a_note_closes_the_replies_it_settled_and_logs_an_email_outcome(db, monkeypatch):
    """2026-11-04: Claude read the business inbox (Jon: 'received the offer, sharing with the sellers'). The note
    closes the waiting reply so the desk sends nothing more, and logs what was heard as an e-mail outcome."""
    from db.models import InboundReply, Interaction
    from tests.factories import add_contact, make_lead
    lead = make_lead(db, sheriff_days=None, stale_listing=True)
    add_contact(db, lead, contact_type="LISTING_AGENT", name="Jon Agent", email="jon@brokerage.example")
    db.add(InboundReply(message_id="<jon@b.test>", lead_id=lead.id, status="needs_approval", verdict="INFO",
                        from_email="jon@brokerage.example", subject="Re: 1 Test St", body_text="x"))
    db.commit()
    key = "k" * 32
    note = cd.seal_note([{"lead": lead.id, "close_replies": "sharing the offer with the sellers",
                          "call": "SPOKE_WARM_FOLLOWUP", "channel": "email", "notes": "received the offer",
                          "followup_at": "2026-11-06T10:00:00"}], cd.public_hex(key))
    assert _ns(cd.apply_note(note, key)) == {"note_done": 1}
    db.expire_all()
    row = db.scalars(select(InboundReply).where(InboundReply.lead_id == lead.id)).one()
    assert row.status == "dismissed" and row.note == "closed from the chat: sharing the offer with the sellers"
    inter = db.scalars(select(Interaction).where(Interaction.lead_id == lead.id)).one()
    assert inter.channel == "email" and inter.next_followup_at == datetime(2026, 11, 6, 10, 0)
    from engine import call_sheet as cs
    t0 = cs.Row(code="A01", tier="T0", lead_id=lead.id, phone="", who="Jon Agent", streets=["1 Test St"], facts="", say="")
    assert cs.refreshed(db, t0).say.startswith("SKIP TODAY: settled by e-mail (sharing the offer")


def test_a_note_changes_the_operators_phone_on_every_email(db, monkeypatch, tmp_path):
    """2026-11-04: the operator moved to a new business number; it reaches the signature, scripts and voicemail line."""
    from core.config import settings
    from engine import human_copy as hc
    from engine import operator_setup
    local = tmp_path / "settings.local.yaml"
    monkeypatch.setattr(operator_setup, "LOCAL_SETTINGS", local)
    monkeypatch.setitem(settings()["operator"], "phone", "(732) 555-0100")
    key = "k" * 32
    note = cd.seal_note([{"operator": {"phone": "908-555-0142", "ssn": "x"}}], cd.public_hex(key))
    assert _ns(cd.apply_note(note, key)) == {"note_done": 1}
    assert settings()["operator"]["phone"] == "(908) 555-0142" and "(908) 555-0142" in hc.signature_lines()
    assert "ssn" not in local.read_text() and "(908) 555-0142" in local.read_text()
    bad = cd.seal_note([{"operator": {"phone": "12345"}}], cd.public_hex(key))
    assert _ns(cd.apply_note(bad, key)) == {"note_done": 0, "note_errors": "ValueError"}


def test_a_refresh_that_runs_long_is_cut_off_and_the_rest_of_the_run_still_happens(db, monkeypatch, tmp_path):
    """2026-11-04: with live listings the pipeline outgrew 45 minutes and the whole run failed; a cut-off now keeps
    what was committed and the run goes on (re-price, sheet, inbox, calendar). 80 minutes before 7 AM, 40 in the day."""
    import subprocess
    seen = []

    def slow(cmd, **kw):
        seen.append(kw["timeout"])
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])
    monkeypatch.setattr(cd.subprocess, "run", slow)
    kw = dict(smtp_factory=None, user=ME, pw="p", desk_key=KEY, root=tmp_path, approve_id=None)
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    early = cd._work("refresh", now=datetime(2026, 11, 5, 5, 17, tzinfo=et), **kw)
    assert early["refresh"] == "cut off at 80 min" and "repriced" in early
    day = cd._work("refresh", now=datetime(2026, 11, 5, 13, 0, tzinfo=et), **kw)
    assert day["refresh"] == "cut off at 40 min" and seen == [80 * 60, 40 * 60]


def test_gmail_dropping_the_line_costs_one_inbox_check_not_the_run(db, monkeypatch, tmp_path):
    """2026-11-05: a TimeoutError and an IMAP "abort" from Gmail each failed a whole desk run (no calendar sync, a red
    run). The inbox step reports it in the counts; the calendar still syncs and the run finishes."""
    import imaplib
    from engine import gcal_sync, gmail_autopilot as gm
    synced = []
    monkeypatch.setattr(gcal_sync, "configured", lambda: True)
    monkeypatch.setattr(gcal_sync, "sync", lambda s, now=None: synced.append(now) or type("R", (), {"error": None})())
    kw = dict(smtp_factory=None, user=ME, pw="p", desk_key=KEY, root=tmp_path, approve_id=None)
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    monkeypatch.setattr(cd, "INBOX_RETRY_WAIT", 0)
    # one timeout is retried at once (2026-11-09: 1 run in 5 lost its inbox check)
    calls = []
    def flaky(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise TimeoutError("timed out")
        return {"ok": True, "poll": {"checked": 2, "matched": 1}, "rows": []}
    monkeypatch.setattr(gm, "run_inbox", flaky)
    monkeypatch.setattr(gm, "in_send_hours", lambda now=None: False)
    out = cd._work("dismiss", now=datetime(2026, 11, 5, 16, 20, tzinfo=et), **kw)
    assert "gmail_error" not in out and out["new"] == 2 and out["replies"] == 1 and len(calls) == 2
    synced.clear()
    for exc in (TimeoutError("timed out"), imaplib.IMAP4.abort("socket error: EOF")):
        def boom(*a, _exc=exc, **k):
            raise _exc
        monkeypatch.setattr(gm, "run_inbox", boom)
        out = cd._work("dismiss", now=datetime(2026, 11, 5, 16, 20, tzinfo=et), **kw)
        assert out["gmail_error"] == type(exc).__name__ and out["calendar"] == "ok"
    assert len(synced) == 2


def test_the_night_pricing_run_values_the_new_listings(db, monkeypatch, tmp_path):
    """2026-11-04: the first cloud harvest brought 1,567 unvalued listings; task `value` prices them (70 minutes at
    night, 30 in the day) and every daytime run prices a few more."""
    import swarm.orchestrator as orch
    calls = []

    class Run:
        metrics_json = {"valued": 250, "left_for_next_run": 1300}
    monkeypatch.setattr(orch, "run_agent", lambda name, **kw: calls.append((name, kw)) or Run())
    kw = dict(smtp_factory=None, user=ME, pw="p", desk_key=KEY, root=tmp_path, approve_id=None)
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    night = cd._work("value", now=datetime(2026, 11, 5, 5, 0, tzinfo=et), **kw)      # before 7 AM (no backup)
    assert night["new_valued"] == 250 and night["unvalued_left"] == 1300
    # 2026-11-15 tri-state: the night run harvests the next expansion group first, then values for 55 minutes
    assert calls[0] == ("stale_listings", {"rotation_only": True, "rotation_groups": 1, "rotation_minutes": 15})
    assert calls[1] == ("value_new_listings", {"cap": 600, "max_minutes": 55})
    # 1,300 still unvalued at night: desk.yml sees the marker and starts another value run (until 3:45 AM)
    assert night["value_more"] == 1 and (tmp_path / "data" / "cloud" / "value_more").exists()
    cd._work("value", now=datetime(2026, 11, 5, 13, 0, tzinfo=et), **kw)
    assert calls[2][0] == "value_new_listings" and calls[2][1]["max_minutes"] == 30   # no harvest in the day


def test_a_note_hands_the_listing_to_the_colleague_the_agent_named(db, monkeypatch):
    """2026-11-04: "Please contact Geri, who I've CC'd" (the agent was travelling): the note finds the lead by its
    street, saves Geri as the listing agent's e-mail and sends the answer to her in the same thread."""
    from tests.factories import add_contact, make_lead
    lead = make_lead(db, sheriff_days=None, stale_listing=True)
    add_contact(db, lead, contact_type="LISTING_AGENT", name="Jacqui Agent", email="jacqui@broker.example",
                company="Sample Realty")
    db.commit()
    sent = []
    monkeypatch.setattr(gm, "send_custom_reply", lambda s, lead_id, text, **kw: sent.append((lead_id, kw["to"])))
    monkeypatch.setattr(gm, "resolve_lead", lambda s, ref: lead.id if ref == "1 Test St" else 0)
    key = "k" * 32
    note = cd.seal_note([{"street": "1 Test St", "agent_email": "Geri@Broker.Example", "agent_name": "Geri Agent",
                          "reply": "Hi Geri, Jacqui pointed me to you."}], cd.public_hex(key))
    assert _ns(cd.apply_note(note, key)) == {"note_done": 1}
    assert sent == [(lead.id, "geri@broker.example")]
    db.expire_all()
    geri = [c for c in lead.contacts if c.email == "geri@broker.example"]
    assert geri and geri[0].name == "Geri Agent" and geri[0].company == "Sample Realty"
    bad = cd.seal_note([{"lead": lead.id, "agent_email": "not-an-address"}], cd.public_hex(key))
    assert cd.apply_note(bad, key)["note_errors"] == "ValueError"


def test_a_note_saves_the_size_an_agent_gave_and_revalues_the_house(db, monkeypatch):
    """2026-11-06: Mitchell sent "2 beds, 2 full baths" and the rows that said "agree to nothing (the living area
    isn't on record)" had no way to take the size an agent states. The note saves it and re-values the house live."""
    from engine import offer_math
    from tests.factories import make_lead
    lead = make_lead(db, sheriff_days=None, stale_listing=True)
    lead.property.sqft = None
    db.commit()
    seen = []

    class Firm:
        tier = "firm"

    monkeypatch.setattr(offer_math, "firm_up", lambda s, l, **kw: seen.append((l.id, l.property.sqft)) or Firm())
    key = "k" * 32
    note = cd.seal_note([{"lead": lead.id, "sqft": "1,450", "beds": 2, "baths": 2}], cd.public_hex(key))
    assert _ns(cd.apply_note(note, key)) == {"note_done": 1, "facts_saved": 1, "now_firm": 1}
    db.expire_all()
    prop = db.get(type(lead.property), lead.property.id)
    assert (prop.sqft, prop.sqft_source, prop.beds, prop.baths) == (1450, "agent", 2, 2)
    assert seen == [(lead.id, 1450)]
    bad = cd.seal_note([{"lead": lead.id, "sqft": 14}], cd.public_hex(key))
    assert _ns(cd.apply_note(bad, key)) == {"note_done": 0, "note_errors": "ValueError"}


def test_the_call_sheet_can_be_paused_and_todays_blocks_cleared(db, monkeypatch, tmp_path):
    """2026-11-09: the operator stopped the 100-call MLS sheet. CALL_SHEET=off builds no sheet and clears today's
    frozen one, so its call blocks leave the calendar on the next sync."""
    from db.models import SwarmState
    from engine import call_sheet as cs
    db.add(SwarmState(key=cs.STATE_KEY, value_json={"date": "2026-11-09", "rows": [{"code": "A01"}]}))
    db.commit()
    monkeypatch.setenv("CALL_SHEET", "off")
    kw = dict(now=datetime(2026, 11, 9, 7, 30), smtp_factory=None, user=ME, pw="p", desk_key=KEY, root=tmp_path)
    assert cd._work("run", approve_id=None, **kw)["call_sheet"] == 0
    db.expire_all()
    assert not (db.get(SwarmState, cs.STATE_KEY).value_json or {}).get("rows")
    assert cs.stored(db, datetime(2026, 11, 9).date()) == []


def test_a_note_can_ask_the_desk_for_its_own_number(db, monkeypatch):
    """2026-11-09: the operator wants every warm thread answered with our number today. Claude writes the words with
    "{price}" and "price": "firm" / "final" / "sent"; the desk writes in its own locked number (never one typed from
    memory) and refuses a house that may not get a number in writing."""
    from engine import offer_math
    from engine.offer_math import FirmOffer
    from tests.factories import make_lead
    lead = make_lead(db, sheriff_days=None, stale_listing=True)
    db.commit()
    state = {"f": FirmOffer("firm", offer=300000, final=305000, buyer_max=310000, ask=330000, opening=300000)}
    from dataclasses import replace as fresh
    monkeypatch.setattr(offer_math, "firm_offer", lambda l, s=None, **kw: fresh(state["f"], reasons=list(state["f"].reasons)))
    assert offer_math.note_price(db, lead, "firm") == 300000
    assert offer_math.note_price(db, lead, "final") == 305000
    with pytest.raises(ValueError):
        offer_math.note_price(db, lead, "sent")                     # nothing in writing yet
    lead.offer_amount = 302000
    assert offer_math.note_price(db, lead, "firm") == 302000        # never under a number already sent
    assert offer_math.note_price(db, lead, "sent") == 302000
    # ask-first or too far apart only on the reach: the agent asked, so the same offer math is stated
    state["f"] = FirmOffer("skip", final=305000, buyer_max=310000, ask=480000, opening=280000,
                           reasons=["our final is 64% of the ask (under 65%): too far apart to call or write"])
    lead.offer_amount = None
    assert offer_math.note_price(db, lead, "firm") == 280000
    for reasons in (["the living area isn't on record"], ["wrong parcel"],
                    ["move-in-ready or new listing: retail buyers outbid an investor"]):
        state["f"] = FirmOffer("ask_first", final=305000, buyer_max=310000, ask=330000, opening=290000, reasons=reasons)
        with pytest.raises(ValueError):
            offer_math.note_price(db, lead, "firm")
    state["f"] = FirmOffer("firm", offer=300000, final=305000, buyer_max=310000, ask=330000, opening=300000)
    lead.offer_amount = 320000                                      # a re-check fell under what we already offered
    with pytest.raises(ValueError):
        offer_math.note_price(db, lead, "final")
    lead.offer_amount = None
    db.commit()

    sent = []
    monkeypatch.setattr(gm, "send_custom_reply", lambda s, lead_id, text, **kw: sent.append((lead_id, text, kw)))
    key = "k" * 32
    note = cd.seal_note([{"lead": lead.id, "reply": "Hi Pat, my number is {price}, cash, as-is.", "price": "firm"},
                         {"lead": lead.id, "reply": "Hi Pat, my number is 300K.", "price": "final"}],
                        cd.public_hex(key))
    assert _ns(cd.apply_note(note, key)) == {"note_done": 1, "desk_priced": 1, "note_errors": "ValueError"}
    [(lid, text, kw)] = sent
    assert lid == lead.id and text == "Hi Pat, my number is $300,000, cash, as-is."
    assert kw["price"] == 300000 and kw["allow_over_walkaway"] is True
    state["f"] = FirmOffer("ask_first", final=305000, buyer_max=310000, ask=330000, opening=290000,
                           reasons=["the comparable sales are old (median 20 months)"])
    sent.clear()
    note = cd.seal_note([{"lead": lead.id, "reply": "my number is {price}", "price": "firm"}], cd.public_hex(key))
    assert _ns(cd.apply_note(note, key)) == {"note_done": 0, "note_errors": "ValueError"} and sent == []


def test_a_refused_desk_price_sends_the_items_fallback_and_never_undercuts_an_older_option(db, monkeypatch):
    """2026-11-09: every warm thread had to be answered today. A house that may not get a number in writing (no living
    area) gets the item's no-price "fallback" instead; "at_least" keeps an older two-option offer's higher option."""
    from dataclasses import replace as fresh
    from engine import offer_math
    from engine.offer_math import FirmOffer
    from tests.factories import make_lead
    lead = make_lead(db, sheriff_days=None, stale_listing=True)
    db.commit()
    state = {"f": FirmOffer("firm", offer=270000, final=290000, buyer_max=295000, ask=380000, opening=270000)}
    monkeypatch.setattr(offer_math, "firm_offer", lambda l, s=None, **kw: fresh(state["f"], reasons=list(state["f"].reasons)))
    assert offer_math.note_price(db, lead, "firm", at_least=284700) == 284700
    with pytest.raises(ValueError):
        offer_math.note_price(db, lead, "firm", at_least=295000)        # above today's final: the operator decides
    sent = []
    monkeypatch.setattr(gm, "send_custom_reply", lambda s, lead_id, text, **kw: sent.append((text, kw["price"])))
    key = "k" * 32
    state["f"] = FirmOffer("ask_first", final=290000, buyer_max=295000, ask=380000, opening=270000,
                           reasons=["the living area isn't on record"])
    note = cd.seal_note([{"lead": lead.id, "reply": "my number is {price}", "price": "firm",
                          "fallback": "What's the square footage? I'll send a number the same day."}], cd.public_hex(key))
    assert _ns(cd.apply_note(note, key)) == {"note_done": 1, "desk_fallback": 1, "desk_fallback_why": "no_sqft"}
    assert sent == [("What's the square footage? I'll send a number the same day.", None)]


def test_fallback_codes_name_the_reason_not_the_house():
    assert cd.fallback_code("the comparable sales are old (median 30 months)") == "old_comps"
    assert cd.fallback_code("the living area isn't on record") == "no_sqft"
    assert cd.fallback_code("not underwritten") == "not_underwritten"
    assert cd.fallback_code("something new") == "other"


def test_the_burn_task_prints_each_jobs_counts_as_flat_numbers(db, monkeypatch, tmp_path):
    """The public run log keeps flat numbers only (manage.py cloud --run), so the per-job table is flattened."""
    from engine import ai_batch
    monkeypatch.setattr(ai_batch, "burn", lambda minutes, poll_seconds: {
        "ai_spent": 58.35, "ai_jobs": {"A": {"spent": 20.5, "done": 9000, "rejected": 40, "errors": 0, "left": 0},
                                       "C": {"spent": 6.1, "done": 1900, "rejected": 30, "errors": 0, "left": 1200}}})
    kw = dict(now=datetime(2026, 11, 15, 6, 30), smtp_factory=None, user=ME, pw="p", desk_key=KEY, root=tmp_path)
    out = cd._work("burn", approve_id=None, **kw)
    assert out["ai_spent"] == 58.35 and "ai_jobs" not in out
    assert out["ai_A_done"] == 9000 and out["ai_A_left"] == 0 and out["ai_C_left"] == 1200 and out["ai_C_spent"] == 6.1


def test_a_note_saves_the_condition_an_agent_gave_and_every_valuation_uses_it(db, monkeypatch):
    """2026-11-15, 18 Ellery Road: "Roof is 17 years old in great condition, kitchen is a few years old." The desk had no
    way to take an agent's first-hand condition, so its repairs stayed at the listing / age guess. A note's
    "condition" (light / medium / heavy) is saved on the property and wins in the live valuation and in every
    re-price after it."""
    from engine import offer_math, rehab
    from engine.underwriter import reprice
    from tests.factories import make_lead
    lead = make_lead(db, sheriff_days=None, stale_listing=True, listing_text="Sold as-is, needs work.")
    db.commit()

    class Firm:
        tier = "ask_first"

    monkeypatch.setattr(offer_math, "firm_up", lambda s, l, **kw: Firm())
    key = "k" * 32
    note = cd.seal_note([{"lead": lead.id, "condition": "light",
                          "condition_facts": "roof 17 yrs old in great condition, kitchen a few years old"}],
                        cd.public_hex(key))
    assert _ns(cd.apply_note(note, key)) == {"note_done": 1, "facts_saved": 1, "now_firm": 0}
    db.expire_all()
    prop = db.get(type(lead.property), lead.property.id)
    tier, why = rehab.agent_tier(prop)
    assert tier == "LIGHT" and "roof 17 yrs" in why
    # the live path: the agent's word beats "needs work" in the listing
    est = rehab.estimate(1500, 1950, listing_text="Sold as-is, needs work.", agent=(tier, why))
    assert est.tier == "LIGHT" and est.cost == est.by_tier["LIGHT"]
    # the offline re-price uses it too
    cur = prop.current_valuation
    assert cur is not None
    cur.sqft_used, cur.rehab_tier = 1500, "HEAVY"
    db.flush()
    val = reprice(db, prop)
    assert val.rehab_tier == "LIGHT" and "listing agent says" in val.assumptions_json["rehab_from_agent"]
    assert val.est_repair_cost == rehab.priced_cost("LIGHT", int(cur.sqft_used), prop.year_built)
    bad = cd.seal_note([{"lead": lead.id, "condition": "pristine"}], cd.public_hex(key))
    assert _ns(cd.apply_note(bad, key)) == {"note_done": 0, "note_errors": "ValueError"}


def test_a_note_item_with_not_before_waits_for_its_time_and_skips_if_already_answered(db):
    """2026-11-17: replies written at 2 AM go out on the first desk run after 8 AM, laptop open or not; an item whose
    agent already got an e-mail from us after it was queued is dropped, never sent on top."""
    from db.models import Interaction, InboundReply, SwarmState
    from tests.factories import add_contact, make_lead
    a = make_lead(db, sheriff_days=None, stale_listing=True)
    b = make_lead(db, sheriff_days=None, stale_listing=True)
    for lead, who in ((a, "amy@a.example"), (b, "bo@b.example")):
        add_contact(db, lead, contact_type="LISTING_AGENT", name="Agent", email=who)
        db.add(InboundReply(message_id=f"<{who}>", lead_id=lead.id, status="needs_approval", verdict="INFO",
                            from_email=who, subject="Re: x", body_text="x"))
    db.commit()
    key = "k" * 32
    night = datetime(2026, 11, 17, 7, 0, tzinfo=timezone.utc)   # 2 AM Eastern, whatever the machine's TZ
    note = cd.seal_note([{"lead": a.id, "close_replies": "x", "not_before": "2026-11-17T08:00:00"},
                         {"lead": b.id, "close_replies": "y", "not_before": "2026-11-17T08:00:00"}], cd.public_hex(key))
    out = cd.apply_note(note, key, now=night)
    assert out == {"note_done": 0, "note_scheduled": 2}
    assert cd.run_scheduled(now=datetime(2026, 11, 17, 12, 30, tzinfo=timezone.utc)) == {"scheduled_applied": 0, "scheduled_waiting": 2}
    db.add(Interaction(lead_id=b.id, channel="email", outcome="AGENT_FOLLOWUP_SENT",
                       occurred_at=datetime(2026, 11, 17, 7, 55)))           # the desk answered Bo first
    db.commit()
    out = cd.run_scheduled(now=datetime(2026, 11, 17, 13, 4, tzinfo=timezone.utc))      # 8:04 AM Eastern
    assert out["scheduled_applied"] == 1 and out["scheduled_skipped"] == 1 and out["scheduled_note_done"] == 1
    assert "scheduled_failed" not in out
    db.expire_all()
    assert db.scalars(select(InboundReply).where(InboundReply.lead_id == a.id)).one().status == "dismissed"
    assert db.scalars(select(InboundReply).where(InboundReply.lead_id == b.id)).one().status == "needs_approval"
    assert (db.get(SwarmState, cd.SCHEDULE_KEY).value_json or {}).get("items") == []
    assert cd.run_scheduled(now=datetime(2026, 11, 17, 13, 10, tzinfo=timezone.utc)) == {}


def test_the_revalue_task_runs_one_long_trickle_pass(db, monkeypatch, tmp_path):
    """Task `revalue` clears the flagged-comps backlog in one long pass (the daytime trickle does 3 a run)."""
    from engine import offer_math
    seen = {}

    def fake(s, **kw):
        seen.update(kw)
        return {"trickle": 120, "trickle_left": 651}
    monkeypatch.setattr(offer_math, "trickle", fake)
    kw = dict(now=datetime(2026, 11, 17, 6, 30), smtp_factory=None, user=ME, pw="p", desk_key=KEY, root=tmp_path)
    out = cd._work("revalue", approve_id=None, **kw)
    assert out["revalued"] == 120 and out["revalue_left"] == 651
    assert seen["budget_seconds"] == cd.REVALUE_MINUTES * 60 and seen["limit"] >= 500


def test_every_task_desk_yml_offers_is_a_cli_choice():
    """2026-11-17: task `revalue` was added to desk.yml and cloud_desk but not to manage.py's --task choices, so the run
    died in argparse (exit 2). Every task the workflow's input names must be accepted by `manage.py cloud --task`."""
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    desc = re.search(r'task:\s*\n\s*description:\s*"([^"]+)"', (root / ".github/workflows/desk.yml").read_text()).group(1)
    offered = {m.split()[0] for m in desc.split("|")}
    src = (root / "manage.py").read_text()
    choices = set(re.findall(r'"([a-z-]+)"', re.search(r'cl\.add_argument\("--task".*?choices=\[([^\]]+)\]', src).group(1)))
    assert offered - {"forget"} <= choices, offered - choices
