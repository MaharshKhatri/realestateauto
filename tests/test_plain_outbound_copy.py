"""2026-12-03: outbound copy reads like a person. No "Reply STOP" / reply "no more" boilerplate; a cold e-mail keeps one plain
opt-out sentence, a reply in a live thread keeps none, and stop requests are still honored silently."""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import national_autopilot as na  # noqa: E402

from core.config import settings  # noqa: E402
from engine import auto_negotiator as an  # noqa: E402
from engine import firm_outbox as fo  # noqa: E402
from engine import human_copy as hc  # noqa: E402
from engine import reply_negotiator as rn  # noqa: E402

BOT = re.compile(r"(?i)reply\s+stop|reply\s+\"?no more|\bstop to (?:opt|unsubscribe)|please say stop")
LEGACY = ("Hi Pat,\n\nIs 123 Oak St still available?\n\nThanks,\nMaharsh\n\nMaharsh Khatri, 1 Test Rd, Testville, OH 43000\n"
          "If you'd rather not hear from me, reply \"no more\".")


@pytest.fixture
def operator(monkeypatch):
    monkeypatch.setattr(hc, "operator", lambda: {"name": "Maharsh Khatri", "first": "Maharsh", "company": "Maharsh Khatri", "phone": "5550001234",
                                                 "email": "test@example.com", "postal": "1 Test Rd, Testville, OH 43000"})
    monkeypatch.setitem(settings(), "outreach", {**settings()["outreach"], "signature_brand": "Khatri Acquisitions"})


def test_no_source_file_writes_a_reply_stop_line():
    """The web form's consent checkbox (engine/inbound.py) is the one place the words belong; human_copy holds the pattern
    that removes them."""
    hits = []
    for path in [*ROOT.glob("engine/**/*.py"), *ROOT.glob("scripts/*.py")]:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not re.search(r"Reply STOP|reply STOP", line):
                continue
            if path.name == "sms_gateway.py" and line.startswith("OPT_OUT_TEXT = "):
                continue              # the carrier notice on a first program text to a number (never in a conversation)
            if path.name == "human_copy.py" or (path.name == "inbound.py" and "CONSENT" in "".join(path.read_text().splitlines()[max(0, number - 4):number]).upper()):
                continue
            hits.append(f"{path.relative_to(ROOT)}:{number}")
    assert hits == []


def test_a_cold_email_keeps_the_postal_line_and_one_plain_opt_out(operator):
    sent = na.clean_footer(LEGACY)
    assert not BOT.search(sent)
    assert sent.rstrip().endswith(hc.OPT_OUT_LINE) and "1 Test Rd" in sent
    assert "Thanks,\nMaharsh\nKhatri Acquisitions\n" in sent
    assert na.clean_footer(sent) == sent                                     # once
    assert na.copy_problems(sent) == []


def test_a_cold_email_without_any_opt_out_is_still_refused(operator):
    assert any("opt-out" in p for p in na.copy_problems(LEGACY.rsplit("\n", 1)[0]))


def test_a_reply_has_no_footer_at_all(operator):
    for body in (an.with_footer("Hi Pat,\n\nCould you send photos?", state="OH"), hc.strip_reply_footer(LEGACY)):
        assert not BOT.search(body) and hc.OPT_OUT_LINE not in body and "no more" not in body and "1 Test Rd" not in body
    assert an.with_footer("Hi Pat,\n\nCould you send photos?", state="OH") == "Hi Pat,\n\nCould you send photos?\n\nThanks,\nMaharsh\nKhatri Acquisitions"


def test_an_indiana_reply_keeps_the_statutory_lines_and_legal_name(operator):
    body = hc.strip_reply_footer(an.with_footer("Hi Pat,\n\nCould you send photos?", state="IN"))
    assert na.state_rules().required["IN"].sentence in body and "Maharsh Khatri" in body
    assert hc.OPT_OUT_LINE not in body and not BOT.search(body)


def test_texts_carry_no_opt_out_boilerplate():
    assert hc.lint("Hi Pat, is 123 Oak St still available?", sms=True) == []
    assert hc.lint("Hi Pat, is 123 Oak St still available? Reply STOP to opt out.", sms=True) == ["opt-out boilerplate"]


STOPS = ["STOP", "Stop.", "UNSUBSCRIBE", "unsubscribe", "CANCEL", "Quit", "Please don't email me again.", "Do not email me.",
         "I'd rather you not email me, thanks", "Please stop emailing me", "Yes please don't", "no more", "Remove me from your list"]


@pytest.mark.parametrize("words", STOPS)
def test_stop_requests_are_honored_without_being_asked_for(words):
    assert na.is_opt_out(words), words


@pytest.mark.parametrize("words", ["Can you cancel the Tuesday showing and send photos?", "The seller will quit claim the lot to the heir.",
                                   "Please don't contact the seller directly, call me.", "Yes it is still available, send your offer.",
                                   hc.OPT_OUT_LINE])
def test_ordinary_replies_are_not_stop_requests(words):
    assert not na.is_opt_out(words), words


def test_our_own_sentence_never_reads_as_their_stop():
    assert not an._HARD_STOP.search(hc.OPT_OUT_LINE) and not an._OPT_WORDS.search(hc.OPT_OUT_LINE)
    assert "OPT_OUT" not in rn.parse_reply(hc.OPT_OUT_LINE).intents
    assert fo.classify(hc.OPT_OUT_LINE) != "opt_out"


@pytest.mark.parametrize("words", ["STOP", "CANCEL", "QUIT", "unsubscribe"])
def test_every_reply_reader_honors_a_bare_stop_word(words):
    assert an._OPT_WORDS.search(words) or na.is_opt_out(words)
    assert "OPT_OUT" in rn.parse_reply(words).intents
    assert fo.classify(words) == "opt_out"


def test_a_text_stop_goes_on_the_global_phone_list_and_other_texts_only_alert(monkeypatch):
    from engine import ceo_negotiator as ceo

    seen = {"suppressed": [], "mail": [], "push": 0}
    monkeypatch.setattr(an._na(), "load_state", lambda *a, **k: {})
    monkeypatch.setattr(an._na(), "suppress_global", lambda st, **kw: seen["suppressed"].append(kw["phones"]))
    monkeypatch.setattr(an._na(), "mail_self", lambda subject, body: seen["mail"].append(subject))
    monkeypatch.setattr(ceo.push_notify, "send_push", lambda *a, **k: seen.__setitem__("push", seen["push"] + 1))
    ceo.handle_sms_inbound({"from_phone": "+15550001234", "text": "STOP", "message_id": "m1"})
    ceo.handle_sms_inbound({"from_phone": "+15550001234", "text": "Is Friday ok for photos?", "message_id": "m2"})
    assert seen["suppressed"] == [["+15550001234"]] and seen["mail"] == ["[SMS-REPLY] +15550001234"] and seen["push"] == 1


def test_texts_queue_until_the_carriers_provision_the_campaign(tmp_path, monkeypatch):
    import telnyx_campaign_check as tc

    from engine.sms_gateway import campaign_open

    assert campaign_open(tmp_path)                                              # no gate file: nothing is held
    monkeypatch.setenv("SMS_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("TELNYX_CAMPAIGN_ID", "c-1")
    monkeypatch.setenv("SMS_FROM_NUMBER", "+15550001234")
    calls = []

    def api(status, links):
        def call(method, path, data=None):
            calls.append(method)
            if "phone_number_campaigns" not in path:
                return 200, {"campaignStatus": status}
            return (200, {"records": links}) if method == "GET" else (201, {"assignmentStatus": "ASSIGNED"})
        return call

    gate = tc.check(api("MNO_PENDING", []))
    tc.write_gate(gate)
    assert not gate["provisioned"] and not campaign_open(tmp_path) and "POST" not in calls      # never linked while pending
    gate = tc.check(api("MNO_PROVISIONED", []))
    tc.write_gate(gate)
    assert gate["approved"] and not gate["provisioned"] and "POST" not in calls
    gate = tc.check(api("MNO_PROVISIONED",[{"campaignId":"c-1","phoneNumber":"+15550001234","assignmentStatus":"ASSIGNED"}]))
    tc.write_gate(gate)
    assert gate["provisioned"] and campaign_open(tmp_path)
    assert not tc.check(lambda *a, **k: (0, {}))["provisioned"]                     # an unreachable API changes nothing


def test_the_text_follow_up_list_is_agents_a_day_old_who_have_not_answered(monkeypatch):
    from datetime import datetime, timedelta

    import sms_followups as sf

    now = datetime(2026, 12, 4, 11, 0, tzinfo=sf.na.ET)
    account = sf.na.Account("primary", "o@gmail.com", "pw", True)
    monkeypatch.setattr(sf.na, "load_accounts", lambda: [account])
    monkeypatch.setattr(sf.na, "suppression_reason", lambda to, when: None)

    def rec(n, hours, **extra):
        return {"item": str(n), "to": f"a{n}@x.test", "street": f"{n} Oak St", "state": "OH", "track": "deal", "status": "sent",
                "account": "primary", "message_id": f"<{n}@x>", "timestamp": sf.na.utc_iso(now - timedelta(hours=hours)), **extra}

    st = {"sends": [rec(1, 30), rec(2, 5), rec(3, 60), rec(4, 30), rec(5, 30, kind="touch2")], "do_not_contact_phones": []}
    queue = [{"id": str(n), "agent_name": "Pat Sample", "phone": f"(555) 000-000{n}"} for n in range(1, 6)]
    answered = [{"kind": "mail", "from": "a4@x.test", "subject": "Re: 4 Oak St", "date": now - timedelta(hours=2), "folder": "inbox",
                 "message_id": "<r@x>", "in_reply_to": "<4@x>", "references": "<4@x>"}]
    monkeypatch.setattr(sf.na, "responded", lambda r, box, own: r["item"] == "4" and bool(box))
    rows = sf.due(now, st, queue, {"primary": answered})
    assert [r["street"] for r in rows] == ["1 Oak St"]
    assert rows[0]["text"].startswith("Hi Pat,") and "STOP" not in rows[0]["text"] and "$" not in rows[0]["text"]
    assert sf.due(now, st, queue, {}) == []                       # an unreadable inbox: nobody is listed
