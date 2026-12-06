"""Five-mailbox reply engine (engine/auto_negotiator.py) and the mail hub CLI (scripts/mail_hub.py): the classifier, the iron gate, the vetted templates, every send-time gate, threaded
sending from the owning mailbox, the shadow -> live auto-qualifier (max one per thread, human-paced delay, window), the approvals file and the daemon hook. No network: a fake
Gmail replaces IMAP / SMTP. Every name, address and street is invented."""
from __future__ import annotations

import importlib
import json
import random
import smtplib
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parent.parent
ET = ZoneInfo("America/New_York")
MON_10 = datetime(2026, 11, 30, 10, 0, tzinfo=ET)              # a Monday, inside every window


@pytest.fixture()
def hub(tmp_path, monkeypatch):
    monkeypatch.setenv("NATIONAL_AUTOPILOT_DROPS", str(tmp_path))
    monkeypatch.setenv("SMTP_USER", "operator@example.com")
    monkeypatch.setenv("SMTP_APP_PASSWORD", "abcdabcdabcdabcd")
    sys.path.insert(0, str(ROOT / "scripts"))
    sys.path.insert(0, str(ROOT))
    try:
        na = importlib.reload(importlib.import_module("national_autopilot"))
        from engine import auto_negotiator as an
        from engine import mi_deal_counter
        monkeypatch.setattr(mi_deal_counter, "COUNTER_PATH", tmp_path / "mi_principal_deals.json")
        importlib.reload(an)
        import mail_hub as mh
        importlib.reload(mh)
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    na.AUTO_NEG_ENABLED = False
    monkeypatch.setattr(na, "disk_ok", lambda path=None: True)
    monkeypatch.setattr(na.hc, "operator", lambda: {"name": "Maharsh", "first": "Maharsh", "company": "Maharsh Khatri", "phone": "", "email": "operator@example.com",
                                                    "postal": "25 Test Way, Edison, NJ 08817"})
    return type("Hub", (), {"na": na, "an": an, "mh": mh, "tmp": tmp_path})


ACCTS = [("primary", "operator@example.com"), ("pool1", "operator.properties@example.com"), ("pool2", "operator.realestate@example.com"),
         ("pool3", "operator.investments@example.com"), ("pool4", "operator.estates@example.com")]


class FakeIO:
    def __init__(self, hub, mail=None):
        na = hub.na
        self.accounts = {i: na.Account(i, u, "pw", i == "primary") for i, u in ACCTS}
        self.mail = mail or {}
        self.sent, self.drafts, self.selfmail, self.sent_msgs, self.fail_send = [], [], [], {}, False
        self.fail_exc = smtplib.SMTPDataError(554, b"5.0.0 rejected")                # a definitive refusal; tests of doubt set OSError / TimeoutError

    def account(self, mb):
        return self.accounts[mb]

    def own_addresses(self):
        return [a.user for a in self.accounts.values()]

    def fetch(self, mailbox, folder, days, *, keep_data=False, relevant=None, only_uid=None):
        out = []
        for m in self.mail.get((mailbox, folder), []):
            if only_uid is not None and m.uid != only_uid:
                continue
            info = {"sender": m.sender, "subject": m.subject, "in_reply_to": m.in_reply_to, "references": " ".join(m.references), "bulk": m.bulk}
            if only_uid is not None or relevant is None or relevant(info):
                out.append(m)
        return out

    def sent_messages(self, mailbox, days=3):
        return list(self.sent_msgs.get(mailbox, []))

    def send(self, msg, mailbox):
        if self.fail_send:
            raise self.fail_exc
        self.sent.append((mailbox, msg))

    def append_draft(self, mailbox, msg):
        self.drafts.append((mailbox, msg))

    def mail_self(self, subject, body):
        self.selfmail.append((subject, body))


def inb(hub, text, *, mailbox="pool3", folder="inbox", uid=1, sender="agent@brokerage.example.com", name="Pat Agent", subject="Re: 4357 W Philadelphia St",
        when=None, mid=None, in_reply_to="<our1@x>", attachments=None, **over):
    an = hub.an
    return an.Inbound(mailbox=mailbox, folder=folder, uid=uid, message_id=mid or f"<m{uid}@brokerage.example.com>", sender=sender, sender_name=name, subject=subject,
                      date=when or (MON_10 - timedelta(minutes=2)).astimezone(timezone.utc), text=text, in_reply_to=in_reply_to, references=[in_reply_to],
                      attachments=attachments or [], **over)


def seed(hub, *, to="agent@brokerage.example.com", street="4357 W Philadelphia St", state="MI", account="pool3", track="deal", mid="<our1@x>", **extra):
    na = hub.na
    st = na.load_state()
    st["sends"].append({"timestamp": (MON_10 - timedelta(days=2)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z"), "to": to, "subject": street, "street": street, "state": state,
                        "message_id": mid, "status": "sent", "track": track, "account": account, **extra})
    na.save_state(st)
    return st


def second_conversation(hub):
    """A second agent on a second house: its own conversation, so its draft does not supersede the first one's (one active draft per conversation, P0 2026-12-01)."""
    seed(hub, to="agent2@brokerage.example.com", street="12 Other Ave", mid="<our2@x>")
    return {"sender": "agent2@brokerage.example.com", "subject": "Re: 12 Other Ave", "in_reply_to": "<our2@x>"}


def index(hub, st):
    return hub.an.build_index(st, [], [])


def verdict(hub, text, **kw):
    kw.setdefault("state", "MI")
    track = kw.pop("track", "deal")
    attachments = kw.pop("attachments", None)
    folder = kw.pop("folder", "inbox")
    return hub.an.classify(inb(hub, text, attachments=attachments, folder=folder), track=track, **kw)


# ---------------------------------------------------------------------------------------------------------------------------------
# the classifier
# ---------------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", [
    "Yes, it's still available.",
    "Yes. Make an offer.",
    "It is available. Feel free to submit an offer.",
    "Still available! Send me your offer.",
    "Hi, 4357 W Philadelphia St is still available.",
    "Yes\n\nThanks,\nPat Agent\nSample Realty | 313-555-0142 | lic# 6501234567\n25 Main St, Detroit, MI 48226",
    "Available. Happy to review whatever you send.",
    "Yes it's active.\n\nOn Mon, Nov 30, 2026 at 9:00 AM Maharsh wrote:\n> Is it still available? Offer $90,000 cash\n> thanks",
])
def test_a_simple_positive_availability_reply_is_auto_eligible(hub, text):
    v = verdict(hub, text)
    assert v.auto_ok and v.scenario == "AUTO_QUAL", v.reasons


IRON = [
    ("It's available, asking $85,000.", "PRICE_FLOOR"),
    ("Yes available. Seller needs 150k.", "PRICE_FLOOR"),
    ("Still available, the seller wants at least 120,000 net.", "PRICE_FLOOR"),
    ("It's available, bottom line is firm.", "PRICE_FLOOR"),
    ("Available, make an offer at $70,000 and we'll see.", "PRICE_FLOOR"),
    ("Yes available. Highest and best by Friday.", "PRICE_FLOOR"),
    ("It's under contract.", "UNDER_CONTRACT"),
    ("Pending right now, but available as a backup.", "UNDER_CONTRACT"),
    ("Yes. Attorney.", "UNDER_CONTRACT"),
    ("It sold last week.", "UNDER_CONTRACT"),
    ("Available, but no assignments.", "NO_ASSIGNMENTS"),
    ("Yes, cash only and no wholesalers please.", "NO_ASSIGNMENTS"),
    ("Available. Please send proof of funds.", "POF_REQUEST"),
    ("Still available, 5k earnest money deposit required.", "POF_REQUEST"),
    ("Available but there is a lien on the title.", "TITLE_LIEN"),
    ("It's in probate but available.", "TITLE_LIEN"),
    ("Please stop emailing me.", "OPT_OUT"),
    ("no more", "OPT_OUT"),
    ("Not interested, available to others though.", "OPT_OUT"),
    ("Remove me from your list or I will report you for spam.", "OPT_OUT"),
    ("My lawyer will be in touch about this unsolicited email.", "OPT_OUT"),
    ("Is it still available?", "AMBIGUOUS"),
    ("Yes, are you a buyer or a realtor?", "AMBIGUOUS"),
    ("Thanks.", "COURTESY_CLOSE"),
    ("Understandable. Thank you very much. Have a great Thanksgiving as well.", "COURTESY_CLOSE"),
    ("Sounds good, will do.", "COURTESY_CLOSE"),
    ("Yes it is available. What day and time work best for you?", "AMBIGUOUS"),
    ("Available. Lockbox is on the door, go any time.", "AMBIGUOUS"),
    ("Thanks, but it sold last week.", "UNDER_CONTRACT"),
    ("Let me check with the seller.", "AMBIGUOUS"),
    ("Not available anymore, it is not available.", "AMBIGUOUS"),
]


@pytest.mark.parametrize("text,scenario", IRON)
def test_everything_else_is_iron_gate_with_a_named_scenario(hub, text, scenario):
    v = verdict(hub, text)
    assert not v.auto_ok and v.scenario == scenario, (v.scenario, v.reasons)


def test_sold_as_is_and_being_sold_describe_the_condition_and_back_on_the_market_is_availability(hub):
    assert verdict(hub, "Yes, it is back on the market. It is being sold as-is and will need work.").auto_ok
    assert verdict(hub, "Available. Sold as is.").auto_ok
    assert verdict(hub, "Back on the market.").auto_ok
    assert verdict(hub, "It was sold last week.").scenario == "UNDER_CONTRACT"
    assert verdict(hub, "Sold.").scenario == "UNDER_CONTRACT"


def test_a_street_number_a_phone_a_license_and_a_zip_are_not_money(hub):
    v = verdict(hub, "Yes, 4357 W Philadelphia St Detroit MI 48204 is available. Call 313-555-0142 or (313) 555-0199. License # 0897105. MLS 2026123456")
    assert v.auto_ok, v.reasons


def test_an_attachment_is_iron_but_a_tiny_inline_signature_logo_is_not(hub):
    an = hub.an
    pdf = [an.Attachment("contract.pdf", "application/pdf", 90_000)]
    logo = [an.Attachment("signature-logo.png", "image/png", 4_000, inline=True)]
    photo_inline = [an.Attachment("IMG_1.jpg", "image/jpeg", 300_000, inline=True)]
    assert verdict(hub, "Yes available.", attachments=pdf).scenario == "ATTACHMENT_RECEIVED"
    assert verdict(hub, "Yes available.", attachments=photo_inline).scenario == "ATTACHMENT_RECEIVED"
    assert verdict(hub, "Yes available.", attachments=logo).auto_ok


def test_a_buyer_or_partner_reply_is_never_auto_eligible(hub):
    v = verdict(hub, "Yes, I'm interested. Send details.", track="partner")
    assert not v.auto_ok and v.scenario == "BUYER_REPLY"
    assert not verdict(hub, "Still available.", track="partner").auto_ok


def test_a_state_off_the_list_and_the_spam_folder_and_a_marked_thread_are_never_auto(hub):
    assert verdict(hub, "Yes, still available.", state="FL").scenario == "STATE_HOLD"
    assert verdict(hub, "Yes, still available.", state="NJ").scenario == "STATE_HOLD"
    assert verdict(hub, "Yes, still available.", state=None).scenario == "STATE_HOLD"
    assert verdict(hub, "Yes, still available.", folder="spam").scenario == "SPAM_FOLDER"
    assert verdict(hub, "Yes, still available.", status="under_contract").scenario == "UNDER_CONTRACT"
    for st in ("MI", "OH", "IN", "TX", "TN", "AL"):
        assert verdict(hub, "Yes, still available.", state=st).auto_ok


def test_a_long_message_is_not_a_simple_reply(hub):
    assert verdict(hub, "Yes it is available. " + "The seller has owned it for a long time and loves the neighborhood. " * 8).scenario == "AMBIGUOUS"


def test_no_dollar_figure_or_negotiation_word_ever_reaches_auto_ok(hub):
    for text in ("Yes available $1", "available - they want 90k", "available, comps support 120,000", "yes, the net is what matters", "Make an offer, price is firm", "still available. counter at 99",
                 "yes available, seller wants asking", "available. best and final please"):
        assert not verdict(hub, text).auto_ok, text


# ---------------------------------------------------------------------------------------------------------------------------------
# parsing a raw message
# ---------------------------------------------------------------------------------------------------------------------------------
def raw(headers: str, body: str = "Yes available.", html: str | None = None, attach: bool = False) -> bytes:
    from email.message import EmailMessage
    msg = EmailMessage()
    for line in headers.strip().splitlines():
        k, _, v = line.partition(":")
        msg[k] = v.strip()
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")
    if attach:
        msg.add_attachment(b"%PDF-1.4 fake", maintype="application", subtype="pdf", filename="offer terms.pdf")
    return msg.as_bytes()


def test_parse_inbound_flags_bulk_auto_bounce_voice_and_own(hub):
    an = hub.an
    own = ["operator@example.com"]
    base = "From: Pat Agent <pat@brokerage.example.com>\nSubject: Re: 9 B St\nDate: Mon, 30 Nov 2026 09:58:00 -0500\nMessage-ID: <a@x>\nIn-Reply-To: <our1@x>\nReferences: <root@x> <our1@x>"
    m = an.parse_inbound(raw(base), "pool1", "inbox", 7, own_addresses=own)
    assert m.human and m.sender == "pat@brokerage.example.com" and m.sender_name == "Pat Agent" and m.thread_root == "<root@x>" and m.uid == 7
    assert an.parse_inbound(raw(base + "\nList-Unsubscribe: <mailto:x@y>"), "pool1", "inbox", 1, own_addresses=own).bulk
    assert an.parse_inbound(raw(base.replace("pat@brokerage", "no-reply@brokerage")), "pool1", "inbox", 1, own_addresses=own).bulk
    assert an.parse_inbound(raw(base.replace("Re: 9 B St", "Automatic reply: 9 B St")), "pool1", "inbox", 1, own_addresses=own).auto
    assert an.parse_inbound(raw(base.replace("Pat Agent <pat@brokerage.example.com>", "Mail Delivery Subsystem <mailer-daemon@googlemail.com>")), "pool1", "inbox", 1, own_addresses=own).bounce
    assert an.parse_inbound(raw(base.replace("pat@brokerage.example.com", "1555.1555.abc@txt.voice.google.com")), "pool1", "inbox", 1, own_addresses=own).voice
    assert an.parse_inbound(raw(base.replace("pat@brokerage.example.com", "operator@example.com")), "pool1", "inbox", 1, own_addresses=own).own
    html = an.parse_inbound(raw(base, body="", html="<html><body><p>It is <b>available</b></p></body></html>"), "pool1", "inbox", 1, own_addresses=own)
    assert "available" in html.text and "<" not in html.text
    att = an.parse_inbound(raw(base, attach=True), "pool1", "inbox", 1, own_addresses=own, keep_data=True)
    assert [a.filename for a in att.attachments] == ["offer terms.pdf"] and att.attachments[0].data.startswith(b"%PDF")
    assert an.parse_inbound(raw(base, attach=True), "pool1", "inbox", 1, own_addresses=own).attachments[0].data is None


# ---------------------------------------------------------------------------------------------------------------------------------
# the templates
# ---------------------------------------------------------------------------------------------------------------------------------
def test_every_state_discovery_reply_is_price_free_linted_and_passes_its_state_gate(hub):
    an, na = hub.an, hub.na
    acct = na.Account("pool2", "operator.realestate@example.com", "pw")
    for st in sorted(an.AUTO_STATES):
        body = an.with_footer(an.compose("AUTO_QUAL", state=st, first="Pat", street="4357 W Philadelphia St"), state=st, account=acct)
        assert na.hc.lint(body) == [], (st, na.hc.lint(body))
        assert na.state_block({"state": st, "zip": "48204", "city": "Detroit", "track": "deal"}, body) is None, st
        assert "$" not in body and "—" not in body and "–" not in body
        assert "no more" not in body and "rather I not" not in body and "Maharsh" in body and "Test Way" not in body
        assert "partner" not in body.lower() and "proof of funds" not in body.lower()
    mi = an.compose("AUTO_QUAL", state="MI", first="Pat", street="9 B St")
    assert "vacant or occupied" in mi and "roof" in mi and "plumbing" in mi and "blight" in mi and "end of December" in mi and "photos" in mi
    assert "December" not in an.compose("AUTO_QUAL", state="OH", first="Pat", street="9 B St")
    indiana = an.with_footer(an.compose("AUTO_QUAL", state="IN", first="Pat", street="9 B St"), state="IN", account=acct)
    assert "This solicitation is not from a licensed real estate professional." in indiana and "Maharsh Khatri" in indiana
    assert "Private investor / principal; not a licensed real estate agent or broker." in indiana       # a brokerage-sounding mailbox says what it is


def test_every_iron_template_is_vetted_no_number_no_street_no_false_claim(hub):
    an, na = hub.an, hub.na
    acct = na.Account("pool1", "operator.properties@example.com", "pw")
    for sc in ("PRICE_FLOOR", "ATTACHMENT_RECEIVED", "BUYER_REPLY", "NO_ASSIGNMENTS", "POF_REQUEST", "UNDER_CONTRACT", "TITLE_LIEN", "AMBIGUOUS", "STATE_HOLD", "SPAM_FOLDER"):
        core = an.compose(sc, state="OH", first="Pat", street="9 B St")
        body = an.with_footer(core, state="OH", account=acct)
        assert na.hc.lint(body) == [], (sc, na.hc.lint(body))
        assert not an._MONEY.search(an.scrub(core)) and "—" not in body and "9 B St" not in core
        low = core.lower()
        assert "we have proof of funds" not in low and "our partner" not in low and "my partner" not in low and "pre-approved" not in low
    assert an.compose("OPT_OUT", state="OH", first="Pat", street="x") == "" and an.with_footer("", state="OH") == ""
    assert "do not have a proof-of-funds letter" in an.compose("POF_REQUEST", state="OH", first="Pat", street="")
    buyer = an.with_footer(an.compose("BUYER_REPLY", state="OH", first="Pat", street="9 B St"), state="OH", account=acct)
    assert na.partner_copy_problems(buyer, cold=False) == [] and not na._STREET_ADDR.search("\n".join(ln for ln in buyer.splitlines() if "Edison" not in ln))


# ---------------------------------------------------------------------------------------------------------------------------------
# the send-time gates (a reply by hand or by the engine)
# ---------------------------------------------------------------------------------------------------------------------------------
def good_body(hub, state="MI", mailbox="pool3", first="Pat"):
    an, na = hub.an, hub.na
    acct = na.Account(mailbox, dict(ACCTS)[mailbox], "pw")
    return an.with_footer(an.compose("AUTO_QUAL", state=state, first=first, street="4357 W Philadelphia St"), state=state, account=acct)


def check(hub, text="Yes available.", body=None, *, state="MI", auto=False, now=MON_10, io=None, mailbox="pool3", **seedkw):
    st = seed(hub, state=state, **seedkw)
    io = io or FakeIO(hub)
    m = inb(hub, text, mailbox=mailbox)
    rec = index(hub, st).relate(m)
    return hub.an.check_reply(m, body if body is not None else good_body(hub, state, mailbox), rec=rec, io=io, st=st, now=now, auto=auto, state=state), m


def test_a_clean_reply_to_a_known_agent_passes_every_gate(hub):
    res, _ = check(hub)
    assert res.ok, res.problems
    assert res.subject == "Re: 4357 W Philadelphia St" and res.to == "agent@brokerage.example.com"


def test_unknown_senders_stopped_addresses_and_opt_outs_get_no_reply(hub):
    st = hub.na.load_state()
    io = FakeIO(hub)
    m = inb(hub, "Yes available.", sender="stranger@else.example.com", in_reply_to="<nobody@x>", subject="hello")
    res = hub.an.check_reply(m, good_body(hub), rec=index(hub, st).relate(m), io=io, st=st, now=MON_10, auto=False, state="MI")
    assert not res.ok and any("not someone we wrote to" in p for p in res.problems)
    hub.na.atomic_write_json(hub.na.DNC_PATH, ["agent@brokerage.example.com"])
    res, _ = check(hub)
    assert not res.ok and any("do-not-contact" in p for p in res.problems)
    hub.na.atomic_write_json(hub.na.DNC_PATH, [])
    res, _ = check(hub, text="no more")
    assert not res.ok and any("opt-out" in p for p in res.problems)
    res, _ = check(hub, text="Not interested, thanks.")
    assert not res.ok


def test_the_state_gate_blocks_nj_il_and_clearance_states_and_requires_indiana_s_sentence(hub):
    for state in ("NJ", "IL", "PA", "FL", "KS"):
        res, _ = check(hub, state=state)
        assert not res.ok and any("state gate" in p for p in res.problems), state
    ok, _ = check(hub, state="IN")
    assert ok.ok
    no_disclosure = "Hi Pat,\n\nThanks for the reply. Could you send photos?\n\nThanks,\nMaharsh\n\nMaharsh Khatri, 25 Test Way, Edison, NJ 08817\nIf you'd rather not hear from me, reply \"no more\"."
    res, _ = check(hub, body=no_disclosure, state="IN")
    assert not res.ok and any("requires the sentence" in p for p in res.problems)
    res, _ = check(hub, body=no_disclosure.replace("Maharsh Khatri,", "Maharsh Khatri,"), state="MI")
    assert res.ok


def test_michigan_holding_out_words_and_the_principal_deal_limit_block_a_reply(hub, monkeypatch):
    bad = good_body(hub).replace("Thanks for getting back", "As a full-time investor I thank you for getting back")
    res, _ = check(hub, body=bad)
    assert not res.ok and any("forbidden_words" in p and "full-time investor" in p for p in res.problems)
    bad2 = good_body(hub).replace("Interior photos", "As a real estate professional I would like interior photos")
    res, _ = check(hub, body=bad2)
    assert not res.ok and any("real estate professional" in p for p in res.problems)
    from engine import mi_deal_counter as mdc
    for n in range(4):
        mdc.record(f"deal {n}", when=MON_10.date().isoformat())
    res, _ = check(hub)
    assert not res.ok and any("principal-deal limit" in p for p in res.problems)


def test_the_copy_linter_blocks_em_dashes_markdown_and_stock_phrases(hub):
    for edit in ("Interior photos — please", "**Interior photos** please", "I hope this email finds you well.", "- roof\n- furnace"):
        body = good_body(hub).replace("Interior photos or a short video would help.", edit)
        res, _ = check(hub, body=body)
        assert not res.ok and any("copy lint" in p for p in res.problems), edit


def test_an_automatic_reply_must_be_price_free_but_a_human_one_is_not_forced_to_be(hub):
    priced = good_body(hub).replace("Interior photos or a short video would help.", "Interior photos or a short video would help. I can do $65,000 as-is.")
    assert not check(hub, body=priced, auto=True)[0].ok
    res, _ = check(hub, body=priced, auto=False)
    assert res.ok, res.problems


def test_a_partner_thread_never_gets_a_street_address_or_assignment_wording(hub):
    body = good_body(hub, "OH").replace("Thanks for getting back to me", "Thanks for getting back to me about 4357 W Philadelphia St")
    res, _ = check(hub, body=body, state="OH", track="partner")
    assert not res.ok and any("buyer guard" in p and "street address" in p for p in res.problems)
    body2 = good_body(hub, "OH").replace("Thanks for getting back to me", "I can assign the contract to you")
    res, _ = check(hub, body=body2, state="OH", track="partner")
    assert not res.ok and any("assignment wording" in p for p in res.problems)


def test_the_mailbox_reply_cap_and_the_three_minute_gap(hub):
    io = FakeIO(hub)
    now_u = MON_10.astimezone(timezone.utc)
    io.sent_msgs["pool3"] = [(now_u - timedelta(hours=1 + i * 0.1), frozenset({f"a{i}@else.example.com"}), "Re: 9 B St", f"<s{i}@x>") for i in range(30)]
    res, _ = check(hub, io=io)
    assert not res.ok and any("reply cap" in p for p in res.problems)
    io.sent_msgs["pool3"] = [(now_u - timedelta(seconds=60), frozenset({"a@else.example.com"}), "something", "<s@x>")]
    res, _ = check(hub, io=io)
    assert not res.ok and any("3-minute gap" in p for p in res.problems) and res.retry
    io.sent_msgs["pool3"] = [(now_u - timedelta(seconds=200), frozenset({"a@else.example.com"}), "something", "<s@x>")]
    assert check(hub, io=io)[0].ok
    io.sent_msgs["pool3"] = [(now_u - timedelta(seconds=10), frozenset({"operator@example.com"}), "[AUTOPILOT-DAILY] x", "<s@x>")]
    assert check(hub, io=io)[0].ok                                   # a note to ourselves is no gap


def test_hours_window_and_paused_mailbox(hub):
    night = datetime(2026, 11, 30, 21, 0, tzinfo=ET)
    early = datetime(2026, 11, 30, 8, 10, tzinfo=ET)
    assert not check(hub, now=night)[0].ok
    assert check(hub, now=early)[0].ok and check(hub, now=early, auto=True)[0].ok               # by hand and automatic alike: from 8:00 AM (replies go 8 AM-8 PM ET)
    evening = datetime(2026, 11, 30, 19, 0, tzinfo=ET)
    assert check(hub, now=evening)[0].ok and check(hub, now=evening, auto=True)[0].ok
    after = datetime(2026, 11, 30, 20, 0, tzinfo=ET)
    assert not check(hub, now=after)[0].ok and not check(hub, now=after, auto=True)[0].ok       # 8:00 PM sharp is closed
    sunday = datetime(2026, 11, 29, 12, 0, tzinfo=ET)
    assert check(hub, now=sunday)[0].ok and check(hub, now=sunday, auto=True)[0].ok             # Sunday is a reply day (cold mail is not)
    st = seed(hub)
    hub.na.set_pause(st, "Gmail block", MON_10, 7, "pool3")
    m = inb(hub, "Yes available.")
    res = hub.an.check_reply(m, good_body(hub), rec=index(hub, st).relate(m), io=FakeIO(hub), st=st, now=MON_10, auto=True, state="MI")
    assert not res.ok and any("paused" in p for p in res.problems)


def test_voice_relays_bounces_and_our_own_mail_are_never_replied_to(hub):
    st = seed(hub)
    io = FakeIO(hub)
    for flag in ("voice", "bounce", "own", "auto", "bulk"):
        m = inb(hub, "Yes available.", **{flag: True})
        res = hub.an.check_reply(m, good_body(hub), rec=index(hub, st).relate(m), io=io, st=st, now=MON_10, auto=False, state="MI")
        assert not res.ok and any("not a human e-mail thread" in p for p in res.problems), flag


# ---------------------------------------------------------------------------------------------------------------------------------
# sending: threaded, from the owning mailbox, logged, Touch-2 suppressed
# ---------------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("mailbox,user", ACCTS)
def test_a_reply_goes_out_from_the_mailbox_that_owns_the_thread_threaded_and_logged(hub, mailbox, user):
    st = seed(hub, account=mailbox)
    io = FakeIO(hub)
    m = inb(hub, "Yes available.", mailbox=mailbox, mid="<their9@brokerage.example.com>")
    m.references = ["<root@x>", "<our1@x>"]
    res = hub.an.send_reply(m, good_body(hub, "MI", mailbox), io=io, st=st, idx=index(hub, st), now=MON_10)
    assert res.ok, res.problems
    (box, msg), = io.sent
    assert box == mailbox and user in str(msg["From"]) and msg["To"] == "agent@brokerage.example.com"
    assert msg["Subject"] == "Re: 4357 W Philadelphia St" and msg["In-Reply-To"] == "<their9@brokerage.example.com>"
    assert msg["References"] == "<root@x> <our1@x> <their9@brokerage.example.com>" and msg["Message-ID"] == res.message_id and msg["List-Unsubscribe"] is None
    log = json.loads(hub.na.LOG_PATH.read_text())["sends"]
    assert log[-1]["kind"] == "reply" and log[-1]["account"] == mailbox and log[-1]["to"] == "agent@brokerage.example.com" and log[-1]["status"] == "sent" and log[-1]["auto"] is False
    assert hub.na.is_warm(log[-1])                                   # a warm reply never takes a cold slot


def test_re_is_not_doubled_and_a_dry_run_or_a_refusal_sends_nothing(hub):
    assert hub.an.reply_subject("Re: RE: 9 B St") == "Re: 9 B St" and hub.an.reply_subject("9 B St") == "Re: 9 B St"
    st = seed(hub)
    io = FakeIO(hub)
    m = inb(hub, "Yes available.")
    dry = hub.an.send_reply(m, good_body(hub), io=io, st=st, idx=index(hub, st), now=MON_10, dry_run=True)
    assert dry.ok and io.sent == []
    refused = hub.an.send_reply(m, good_body(hub).replace("Thanks for", "$99,000 thanks for"), io=io, st=st, idx=index(hub, st), now=MON_10, auto=True)
    assert not refused.ok and io.sent == [] and not hub.na.LOG_PATH.exists()
    io.fail_send = True
    failed = hub.an.send_reply(m, good_body(hub), io=io, st=st, idx=index(hub, st), now=MON_10)
    assert not failed.ok and any("SMTP failed" in p for p in failed.problems) and not hub.na.LOG_PATH.exists()


def test_a_sent_reply_suppresses_the_touch_2_bump_through_gmail_sent(hub):
    na = hub.na
    st = seed(hub)
    rec = st["sends"][0]
    reply_at = MON_10.astimezone(timezone.utc)
    sent = na.SentIndex(messages=[(reply_at, frozenset({"agent@brokerage.example.com"}), "Re: 4357 W Philadelphia St", "<ourreply@x>")])
    assert na.operator_engaged(rec, sent, na.our_message_ids(st))


# ---------------------------------------------------------------------------------------------------------------------------------
# the engine run: shadow, iron, live
# ---------------------------------------------------------------------------------------------------------------------------------
def engine(hub, io, now=MON_10, st=None, rng=None):
    na = hub.na
    return hub.an.run_once(now, io=io, st_main=st or na.load_state(), queue=[], partners=[], rng=rng or random.Random(7))


def test_default_mode_is_shadow_and_a_clean_reply_is_queued_with_a_draft_and_one_alert_but_not_sent(hub):
    assert hub.an.control() == {"enabled": True, "mode": "shadow_approval", "set": None, "llm_mode": "shadow", "llm_mode_set": False}
    seed(hub)
    io = FakeIO(hub, {("pool3", "inbox"): [inb(hub, "Yes, still available.")]})
    out = engine(hub, io)
    assert out["queued_shadow"] == 1 and out["auto_scheduled"] == 0 and out["auto_sent"] == 0 and io.sent == []
    item, = hub.an.load_approvals()["items"]
    assert item["scenario"] == "AUTO_QUAL" and item["mode"] == "shadow" and item["status"] == "pending" and item["mailbox"] == "pool3" and item["draft"] is True
    assert item["expires"] and "vacant or occupied" in item["body"] and "$" not in item["body"]
    assert len(io.drafts) == 1 and io.drafts[0][0] == "pool3" and io.drafts[0][1]["In-Reply-To"] == "<m1@brokerage.example.com>"
    (subject, body), = io.selfmail
    assert subject.startswith("[APPROVE-REPLY #1]") and "AUTO_QUAL" in subject and "--approvals send 1" in body and "SHADOW" in body
    out2 = engine(hub, io)                                          # the same message again: nothing new, no second alert
    assert out2["queued_shadow"] == 0 and len(hub.an.load_approvals()["items"]) == 1 and len(io.selfmail) == 1 and len(io.drafts) == 1


def test_iron_gate_replies_get_a_scenario_template_an_entry_a_draft_and_one_alert(hub):
    seed(hub)
    cases = {"PRICE_FLOOR": "Available, seller wants $120,000.", "NO_ASSIGNMENTS": "Yes but no assignments.", "POF_REQUEST": "Available. Proof of funds first.",
             "UNDER_CONTRACT": "It's under contract.", "OPT_OUT": "Stop emailing me.", "TITLE_LIEN": "Available, there's a lien."}
    mail = []
    for i, text in enumerate(cases.values()):                         # one conversation each: a second message on the SAME conversation would supersede the first draft
        n = i + 1
        who = f"agent{n}@firm{n}.example.com"                          # a different firm each: an opt-out blocks its whole company domain
        seed(hub, to=who, street=f"{n} Case Ave", mid=f"<case{n}@x>")
        mail.append(inb(hub, text, uid=n, sender=who, subject=f"Re: {n} Case Ave", in_reply_to=f"<case{n}@x>"))
    seed(hub, to="agent20@firm20.example.com", street="20 Case Ave", mid="<case20@x>")
    mail.append(inb(hub, "See attached.", uid=20, sender="agent20@firm20.example.com", subject="Re: 20 Case Ave", in_reply_to="<case20@x>",
                    attachments=[hub.an.Attachment("terms.pdf", "application/pdf", 50_000)]))
    io = FakeIO(hub, {("pool3", "inbox"): mail})
    out = engine(hub, io)
    assert out["queued_iron"] == 7 and out["queued_shadow"] == 0 and io.sent == []
    items = {i["scenario"]: i for i in hub.an.load_approvals()["items"]}
    assert set(items) == set(cases) | {"ATTACHMENT_RECEIVED"}
    for scenario, item in items.items():
        assert item["mode"] == "iron" and item["expires"] is None and item["status"] == "pending"
        assert not hub.an._MONEY.search(hub.an.scrub(item["body"].split("Thanks,\nMaharsh")[0])), scenario
    assert items["OPT_OUT"]["body"] == "" and "No reply is drafted" in [b for s, b in io.selfmail if "OPT_OUT" in s][0]
    assert len(io.selfmail) == 7 and len(io.drafts) == 6                       # an opt-out has no draft


def test_buyer_replies_and_spam_folder_replies_are_queued_never_sent_even_in_live_mode(hub):
    hub.an.set_mode("live")
    seed(hub, to="buyer@fund.example.com", street="", track="partner", mid="<buy1@x>", subject="buy box")
    seed(hub, to="spamagent@brokerage.example.com", street="9 Spam St", mid="<sp1@x>")
    io = FakeIO(hub, {("pool3", "inbox"): [inb(hub, "Yes still available.", sender="buyer@fund.example.com", in_reply_to="<buy1@x>", uid=1, subject="Re: buy box")],
                      ("pool3", "spam"): [inb(hub, "Yes still available.", sender="spamagent@brokerage.example.com", in_reply_to="<sp1@x>", uid=2, folder="spam", subject="Re: 9 Spam St")]})
    out = engine(hub, io)
    assert out["queued_iron"] == 2 and out["auto_scheduled"] == 0 and hub.an.load_state()["pending"] == {}
    assert {i["scenario"] for i in hub.an.load_approvals()["items"]} == {"BUYER_REPLY", "SPAM_FOLDER"}
    engine(hub, io, now=MON_10 + timedelta(hours=2))
    assert io.sent == []


def test_live_mode_schedules_a_delay_of_12_to_25_minutes_then_sends_one_reply_from_the_owning_mailbox(hub):
    hub.an.set_mode("live")
    seed(hub)
    io = FakeIO(hub, {("pool3", "inbox"): [inb(hub, "Yes, still available.", when=MON_10.astimezone(timezone.utc) - timedelta(minutes=1))]})
    out = engine(hub, io)
    assert out["auto_scheduled"] == 1 and out["auto_sent"] == 0 and io.sent == [] and hub.an.load_approvals()["items"] == []
    pend, = hub.an.load_state()["pending"].values()
    delay = (hub.na.parse_iso(pend["send_after"]) - MON_10.astimezone(timezone.utc)).total_seconds() / 60
    assert 12 <= delay <= 25
    assert engine(hub, io, now=MON_10 + timedelta(minutes=5))["auto_sent"] == 0 and io.sent == []        # not yet
    out = engine(hub, io, now=MON_10 + timedelta(minutes=30))
    assert out["auto_sent"] == 1
    (box, msg), = io.sent
    assert box == "pool3" and "operator.investments@example.com" in str(msg["From"]) and msg["In-Reply-To"] == "<m1@brokerage.example.com>" and msg["Subject"] == "Re: 4357 W Philadelphia St"
    body = msg.get_content()
    assert "vacant or occupied" in body and "end of December" in body and "$" not in body and "no more" not in body
    key = hub.na.normalize_street("4357 W Philadelphia St")
    assert key in hub.an.load_state()["auto_qual_sent_at"] and hub.an.load_state()["pending"] == {}
    (subject, receipt), = [m for m in io.selfmail if m[0].startswith("[AUTO-QUAL-SENT]")]
    assert "pool3" in subject and "Nothing else will be sent automatically" in receipt
    assert json.loads(hub.na.LOG_PATH.read_text())["sends"][-1]["auto"] is True and json.loads(hub.na.LOG_PATH.read_text())["sends"][-1]["scenario"] == "AUTO_QUAL"


def test_max_one_automatic_reply_per_thread_a_second_clean_reply_goes_to_the_operator(hub):
    hub.an.set_mode("live")
    seed(hub)
    first = inb(hub, "Yes, still available.", uid=1, when=MON_10.astimezone(timezone.utc) - timedelta(minutes=1))
    io = FakeIO(hub, {("pool3", "inbox"): [first]})
    engine(hub, io)
    engine(hub, io, now=MON_10 + timedelta(minutes=30))
    assert len(io.sent) == 1
    again = inb(hub, "Yes it's still available, make an offer.", uid=2, when=(MON_10 + timedelta(minutes=40)).astimezone(timezone.utc))
    io.mail[("pool3", "inbox")].append(again)
    out = engine(hub, io, now=MON_10 + timedelta(minutes=45))
    assert out["auto_scheduled"] == 0 and out["queued_iron"] == 1 and len(io.sent) == 1
    engine(hub, io, now=MON_10 + timedelta(hours=3))
    assert len(io.sent) == 1                                          # never loops


def test_live_send_waits_for_the_window_and_cancels_on_a_newer_reply_or_an_operator_reply(hub):
    hub.an.set_mode("live")
    seed(hub)
    m = inb(hub, "Yes, still available.", uid=1, when=(MON_10 + timedelta(hours=8)).astimezone(timezone.utc))
    io = FakeIO(hub, {("pool3", "inbox"): [m]})
    evening = MON_10 + timedelta(hours=8, minutes=5)                   # 6:05 PM: scheduled, due at 6:17-6:30
    engine(hub, io, now=evening)
    late = datetime(2026, 11, 30, 20, 30, tzinfo=ET)                  # due, but the reply window closed at 8:00 PM
    assert engine(hub, io, now=late)["auto_sent"] == 0 and io.sent == [] and len(hub.an.load_state()["pending"]) == 1
    # next morning a NEWER message from the same agent: the delayed reply is cancelled into the operator's queue
    io.mail[("pool3", "inbox")].append(inb(hub, "Actually, can you send your best number?", uid=2, when=datetime(2026, 12, 1, 8, 40, tzinfo=ET).astimezone(timezone.utc)))
    out = engine(hub, io, now=datetime(2026, 12, 1, 9, 0, tzinfo=ET))
    assert out["auto_sent"] == 0 and io.sent == [] and hub.an.load_state()["pending"] == {} and out["cancelled"] == 1
    assert any("newer message" in " ".join(i["reasons"]) for i in hub.an.load_approvals()["items"])


def test_live_send_is_dropped_when_the_operator_already_answered_by_hand(hub):
    hub.an.set_mode("live")
    seed(hub)
    m = inb(hub, "Yes, still available.", uid=1, when=MON_10.astimezone(timezone.utc) - timedelta(minutes=1))
    io = FakeIO(hub, {("pool3", "inbox"): [m]})
    engine(hub, io)
    io.sent_msgs["pool3"] = [(MON_10.astimezone(timezone.utc) + timedelta(minutes=8), frozenset({"agent@brokerage.example.com"}), "Re: 4357 W Philadelphia St", "<hand@x>")]
    out = engine(hub, io, now=MON_10 + timedelta(minutes=30))
    assert out["auto_sent"] == 0 and io.sent == [] and out["cancelled"] == 1


def test_a_blocked_send_gate_in_live_mode_goes_to_the_operator_not_out(hub):
    from engine import mi_deal_counter as mdc
    hub.an.set_mode("live")
    seed(hub)
    io = FakeIO(hub, {("pool3", "inbox"): [inb(hub, "Yes, still available.", when=MON_10.astimezone(timezone.utc) - timedelta(minutes=1))]})
    engine(hub, io)
    for n in range(4):
        mdc.record(f"deal {n}", when=MON_10.date().isoformat())       # the Michigan principal-deal limit is reached before the delayed reply is due
    out = engine(hub, io, now=MON_10 + timedelta(minutes=30))
    assert out["auto_sent"] == 0 and io.sent == [] and out["cancelled"] == 1
    assert "principal-deal limit" in " ".join(" ".join(i["reasons"]) for i in hub.an.load_approvals()["items"])
    assert hub.an.load_state()["auto_qual_sent_at"] == {}             # the claim was released: nothing went out


def test_an_old_reply_is_never_auto_answered_even_when_the_baseline_reaches_back(hub):
    hub.an.set_mode("live")
    seed(hub)
    st = hub.an.load_state()
    st["baseline"] = (MON_10 - timedelta(days=5)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    hub.an.save_state(st)
    old = inb(hub, "Yes, still available.", when=MON_10.astimezone(timezone.utc) - timedelta(hours=40))
    out = engine(hub, FakeIO(hub, {("pool3", "inbox"): [old]}))
    assert out["auto_scheduled"] == 0 and out["queued_iron"] == 1
    assert "40 h old" in " ".join(hub.an.load_approvals()["items"][0]["reasons"])


def test_the_first_pass_starts_12_hours_back_and_never_floods_the_operator_with_old_threads(hub):
    seed(hub)
    old = inb(hub, "Available at $90,000.", uid=1, when=MON_10.astimezone(timezone.utc) - timedelta(hours=13))
    fresh = inb(hub, "Available at $95,000.", uid=2, when=MON_10.astimezone(timezone.utc) - timedelta(hours=11))
    io = FakeIO(hub, {("pool3", "inbox"): [old, fresh]})
    out = engine(hub, io)
    assert out["old"] == 1 and out["queued_iron"] == 1 and len(io.selfmail) == 1
    assert hub.an.load_state()["baseline"].startswith("2026-11-30T03:00")


def test_a_reply_the_operator_already_answered_in_that_mailbox_is_not_queued(hub):
    seed(hub)
    m = inb(hub, "Available at $90,000.", uid=1, when=MON_10.astimezone(timezone.utc) - timedelta(hours=2))
    io = FakeIO(hub, {("pool3", "inbox"): [m]})
    io.sent_msgs["pool3"] = [(MON_10.astimezone(timezone.utc) - timedelta(hours=1), frozenset({"agent@brokerage.example.com"}), "Re: 4357 W Philadelphia St", "<hand@x>")]
    out = engine(hub, io)
    assert out["answered"] == 1 and out["queued_iron"] == 0 and io.selfmail == [] and hub.an.load_approvals()["items"] == []


def test_no_more_than_48_hours_is_not_an_opt_out_but_a_bare_no_more_is(hub):
    assert verdict(hub, "We can keep funds at title for no more than 48 hours.").scenario != "OPT_OUT"
    assert verdict(hub, "No more.").scenario == "OPT_OUT" and verdict(hub, "no more").scenario == "OPT_OUT"
    res, _ = check(hub, text="We can keep funds at title for no more than 48 hours.")
    assert res.ok, res.problems
    res, _ = check(hub, text="No more")
    assert not res.ok


def test_all_five_mailboxes_are_read_and_each_reply_is_answered_from_its_own_mailbox(hub):
    hub.an.set_mode("live")
    mail = {}
    for n, (mb, user) in enumerate(ACCTS):
        to = f"agent{n}@brokerage{n}.example.com"
        seed(hub, to=to, street=f"{100 + n} Test St", account=mb, mid=f"<our{n}@x>", state="OH")
        mail[(mb, "inbox")] = [inb(hub, "Yes, still available.", mailbox=mb, sender=to, in_reply_to=f"<our{n}@x>", subject=f"Re: {100 + n} Test St", uid=n + 1,
                                   mid=f"<their{n}@x>", when=MON_10.astimezone(timezone.utc) - timedelta(minutes=1))]
    io = FakeIO(hub, mail)
    out = engine(hub, io)
    assert out["auto_scheduled"] == 5 and out["read"] == 5
    out = engine(hub, io, now=MON_10 + timedelta(minutes=30))
    assert out["auto_sent"] == 5
    assert sorted(box for box, _ in io.sent) == sorted(mb for mb, _ in ACCTS)
    for box, msg in io.sent:
        assert dict(ACCTS)[box] in str(msg["From"])
        n = int(str(msg["To"])[5])
        assert msg["In-Reply-To"] == f"<their{n}@x>"


def test_noise_is_ignored_bounces_ooo_newsletters_voice_relays_unknown_senders_and_our_alerts(hub):
    hub.an.set_mode("live")
    seed(hub)
    mail = [inb(hub, "Yes available", uid=1, bounce=True), inb(hub, "Yes available", uid=2, auto=True), inb(hub, "Yes available", uid=3, bulk=True),
            inb(hub, "Yes available", uid=4, voice=True), inb(hub, "Yes available", uid=5, own=True),
            inb(hub, "Yes available", uid=6, sender="stranger@else.example.com", in_reply_to="<zzz@x>", subject="Re: hello")]
    io = FakeIO(hub, {("pool3", "inbox"): mail})
    out = engine(hub, io)
    assert out["auto_scheduled"] == out["queued_iron"] == out["queued_shadow"] == 0 and hub.an.load_approvals()["items"] == [] and io.selfmail == []


def test_a_courtesy_close_is_kept_on_file_without_a_draft_or_an_alert(hub):
    seed(hub)
    io = FakeIO(hub, {("pool3", "inbox"): [inb(hub, "Understood, thank you. Have a great Thanksgiving.", uid=1)]})
    out = engine(hub, io)
    item, = hub.an.load_approvals()["items"]
    assert out["queued_iron"] == 1 and item["scenario"] == "COURTESY_CLOSE" and item["status"] == "info" and item["body"] == ""
    assert io.selfmail == [] and io.drafts == [] and io.sent == []
    assert hub.mh.cmd_approvals.__name__                           # `--approvals list` shows pending only: an info entry is not a task


def test_an_opt_out_from_someone_already_on_the_do_not_contact_list_raises_no_alert(hub):
    seed(hub)
    hub.na.atomic_write_json(hub.na.DNC_PATH, ["agent@brokerage.example.com"])
    io = FakeIO(hub, {("pool3", "inbox"): [inb(hub, "no more", uid=1)]})
    out = engine(hub, io)
    assert out["already_stopped"] == 1 and out["queued_iron"] == 0 and io.selfmail == [] and hub.an.load_approvals()["items"] == []
    other = FakeIO(hub, {("pool3", "inbox"): [inb(hub, "Please stop emailing me.", uid=2, sender="agent@brokerage.example.com")]})
    hub.na.atomic_write_json(hub.na.DNC_PATH, [])
    assert engine(hub, other)["queued_iron"] == 1                # not stopped yet: the operator is told


def test_the_do_not_contact_list_in_the_senders_state_file_and_whole_domain_entries_count(hub):
    st = seed(hub)
    st["do_not_contact"] = ["@brokerage.example.com"]
    assert hub.an.stopped(st, "agent@brokerage.example.com") and not hub.an.stopped(st, "x@other.example.com")
    st["do_not_contact"] = ["agent@brokerage.example.com"]
    io = FakeIO(hub, {("pool3", "inbox"): [inb(hub, "no more", uid=1)]})
    out = hub.an.run_once(MON_10, io=io, st_main=st, queue=[], partners=[], rng=random.Random(1))
    assert out["already_stopped"] == 1 and io.selfmail == []
    m = inb(hub, "Yes available.")
    res = hub.an.check_reply(m, good_body(hub), rec=index(hub, st).relate(m), io=io, st=st, now=MON_10, auto=False, state="MI")
    assert not res.ok and any("do-not-contact" in p for p in res.problems)


def test_a_mailbox_that_cannot_be_read_never_stops_the_others(hub):
    seed(hub)
    io = FakeIO(hub, {("pool3", "inbox"): [inb(hub, "Yes, still available.")]})
    real = io.fetch

    def flaky(mailbox, folder, days, **kw):
        if mailbox == "pool1":
            raise OSError("IMAP down")
        return real(mailbox, folder, days, **kw)

    io.fetch = flaky
    out = engine(hub, io)
    assert out["errors"] == 2 and out["queued_shadow"] == 1                  # pool1's INBOX and Spam both failed, pool3 still processed


def test_engine_off_does_nothing(hub):
    seed(hub)
    hub.na.atomic_write_json(hub.an.control_path(), {"enabled": False, "mode": "live"})
    io = FakeIO(hub, {("pool3", "inbox"): [inb(hub, "Yes, still available.")]})
    assert engine(hub, io)["read"] == 0 and io.sent == [] and hub.an.load_approvals()["items"] == []


# ---------------------------------------------------------------------------------------------------------------------------------
# approvals and the CLI pieces
# ---------------------------------------------------------------------------------------------------------------------------------
def test_shadow_entries_expire_after_24_hours_and_iron_entries_do_not(hub):
    seed(hub)
    io = FakeIO(hub, {("pool3", "inbox"): [inb(hub, "Yes, still available.", uid=1), inb(hub, "Available at $90,000.", uid=2, **second_conversation(hub))]})
    engine(hub, io)
    out = hub.an.expire_approvals(MON_10 + timedelta(hours=25))
    status = {i["scenario"]: i["status"] for i in hub.an.load_approvals()["items"]}
    assert out == 1 and status == {"AUTO_QUAL": "expired", "PRICE_FLOOR": "pending"}


def cli(hub, monkeypatch, io, *argv):
    class _Monday10(datetime):                                       # the manual reply window is 8 AM-8 PM ET: freeze the hub's clock so the suite passes at any hour
        @classmethod
        def now(cls, tz=None):
            return MON_10.astimezone(tz) if tz else MON_10.replace(tzinfo=None)
    monkeypatch.setattr(hub.mh, "datetime", _Monday10)
    monkeypatch.setattr(hub.an, "GmailIO", lambda: io)
    monkeypatch.setattr(hub.mh.an, "GmailIO", lambda: io)
    return hub.mh.main(list(argv))


def test_cli_approvals_list_edit_send_reject(hub, monkeypatch, capsys):
    seed(hub)
    io = FakeIO(hub, {("pool3", "inbox"): [inb(hub, "Yes, still available.", uid=1), inb(hub, "Available at $90,000.", uid=2, **second_conversation(hub))]})
    engine(hub, io)
    assert cli(hub, monkeypatch, io, "--approvals", "list") == 0
    listing = capsys.readouterr().out
    assert "2 approval(s) pending" in listing and "AUTO_QUAL" in listing and "PRICE_FLOOR" in listing
    edited = hub.tmp / "edit.txt"
    edited.write_text("Hi Pat,\n\nThanks. Could you send the interior photos today?\n", encoding="utf-8")
    assert cli(hub, monkeypatch, io, "--approvals", "edit", "1", "--body-file", str(edited)) == 0
    assert "Interior photos" not in hub.an.get_approval(1)["body"] and "interior photos today" in hub.an.get_approval(1)["body"] and "no more" not in hub.an.get_approval(1)["body"]
    assert cli(hub, monkeypatch, io, "--approvals", "send", "1", "--dry-run") == 0 and io.sent == []
    assert hub.an.get_approval(1)["status"] == "pending"
    io.sent_msgs.clear()
    import mail_hub                                                    # the CLI sends at "now": pin the clock inside the window
    real = hub.an.send_reply

    def pinned(*a, **k):
        k["now"] = MON_10.astimezone(timezone.utc)
        return real(*a, **k)

    monkeypatch.setattr(hub.an, "send_reply", pinned)
    assert cli(hub, monkeypatch, io, "--approvals", "send", "1") == 0
    (box, msg), = io.sent
    assert box == "pool3" and msg["Subject"] == "Re: 4357 W Philadelphia St" and hub.an.get_approval(1)["status"] == "sent"
    with pytest.raises(SystemExit):
        cli(hub, monkeypatch, io, "--approvals", "send", "1")          # already sent
    assert cli(hub, monkeypatch, io, "--approvals", "reject", "2") == 0 and hub.an.get_approval(2)["status"] == "rejected" and len(io.sent) == 1
    with pytest.raises(SystemExit):
        cli(hub, monkeypatch, io, "--approvals", "send", "2")


def test_cli_send_of_an_empty_draft_or_a_refused_one_sends_nothing(hub, monkeypatch, capsys):
    seed(hub)
    io = FakeIO(hub, {("pool3", "inbox"): [inb(hub, "Stop emailing me.", uid=1)]})
    engine(hub, io)
    with pytest.raises(SystemExit):
        cli(hub, monkeypatch, io, "--approvals", "send", "1")          # an opt-out has no draft
    assert io.sent == []


def test_cli_auto_qual_toggle(hub, monkeypatch, capsys):
    io = FakeIO(hub)
    assert cli(hub, monkeypatch, io, "--auto-qual", "status") == 0 and '"mode": "shadow_approval"' in capsys.readouterr().out
    assert cli(hub, monkeypatch, io, "--auto-qual", "on") == 0 and hub.an.control()["mode"] == "live"
    assert cli(hub, monkeypatch, io, "--auto-qual", "off") == 0 and hub.an.control()["mode"] == "shadow_approval"


def test_cli_reply_and_draft_use_the_owning_mailbox_and_finalize_the_body(hub, monkeypatch, capsys):
    seed(hub, state="IN", account="pool2")
    m = inb(hub, "Yes available.", mailbox="pool2", uid=5)
    io = FakeIO(hub, {("pool2", "inbox"): [m]})
    body = hub.tmp / "r.txt"
    body.write_text("Hi Pat,\n\nCould you send photos?", encoding="utf-8")
    real = hub.an.send_reply

    def pinned(*a, **k):
        k["now"] = MON_10.astimezone(timezone.utc)
        return real(*a, **k)

    monkeypatch.setattr(hub.an, "send_reply", pinned)
    assert cli(hub, monkeypatch, io, "--reply", "--mailbox", "pool2", "--uid", "5", "--body-file", str(body), "--dry-run") == 0 and io.sent == []
    out = capsys.readouterr().out
    assert "This solicitation is not from a licensed real estate professional." in out and "Maharsh Khatri" in out and "every gate passed" in out
    assert cli(hub, monkeypatch, io, "--reply", "--mailbox", "pool2", "--uid", "5", "--body-file", str(body)) == 0
    (box, msg), = io.sent
    assert box == "pool2" and "This solicitation is not from a licensed real estate professional." in msg.get_content()
    assert cli(hub, monkeypatch, io, "--draft", "--mailbox", "pool2", "--uid", "5", "--body-file", str(body)) == 0 and len(io.drafts) == 1 and io.drafts[0][0] == "pool2"
    assert len(io.sent) == 1                                          # a draft sends nothing
    with pytest.raises(SystemExit):
        cli(hub, monkeypatch, io, "--reply", "--mailbox", "pool2", "--uid", "999", "--body-file", str(body))


def test_cli_reply_refuses_a_partner_thread_with_a_street_and_a_blocked_state(hub, monkeypatch, capsys):
    seed(hub, state="NJ", account="pool1")
    io = FakeIO(hub, {("pool1", "inbox"): [inb(hub, "Yes available.", mailbox="pool1", uid=3)]})
    body = hub.tmp / "r.txt"
    body.write_text("Hi Pat,\n\nCould you send photos?", encoding="utf-8")
    assert cli(hub, monkeypatch, io, "--reply", "--mailbox", "pool1", "--uid", "3", "--body-file", str(body)) == 1
    assert "REFUSED" in capsys.readouterr().out and io.sent == []


def test_cli_inbox_lists_human_replies_across_all_mailboxes_with_relation(hub, monkeypatch, capsys):
    seed(hub, account="pool3")
    mail = {("pool3", "inbox"): [inb(hub, "Yes, still available.", uid=1)],
            ("pool1", "spam"): [inb(hub, "Hello, interested in your offer", mailbox="pool1", folder="spam", uid=9, sender="someone@else.example.com", in_reply_to="<q@x>", subject="Hi")],
            ("pool2", "inbox"): [inb(hub, "weeklydigestbody", mailbox="pool2", uid=2, bulk=True)]}
    io = FakeIO(hub, mail)
    assert cli(hub, monkeypatch, io, "--inbox", "--mailbox", "all", "--days", "3") == 0
    out = capsys.readouterr().out
    assert "2 human inbound message(s)" in out and "OUR DEAL THREAD (4357 W Philadelphia St, MI)" in out and "other human mail" in out and "weeklydigestbody" not in out
    assert "[pool3] uid 1 (inbox)" in out and "[pool1] uid 9 (spam)" in out and "auto-eligible" in out
    assert cli(hub, monkeypatch, io, "--inbox", "--mailbox", "pool3", "--json") == 0
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 1 and rows[0]["mailbox"] == "pool3" and rows[0]["scenario"] == "AUTO_QUAL"
    with pytest.raises(SystemExit):
        cli(hub, monkeypatch, io, "--inbox", "--mailbox", "pool9")


def test_finalize_body_is_idempotent_and_adds_the_statutory_and_principal_lines(hub):
    mh, na = hub.mh, hub.na
    acct = na.Account("pool2", "operator.realestate@example.com", "pw")
    once = mh.finalize_body("Hi Pat,\n\nCould you send photos?", state="IN", account=acct)
    assert mh.finalize_body(once, state="IN", account=acct) == once
    assert once.count("This solicitation is not from a licensed real estate professional.") == 1 and once.count("Private investor / principal") == 1
    assert "no more" not in once and "Thanks,\nMaharsh" in once
    plain = mh.finalize_body("Hi Pat,\n\nCould you send photos?\n\nThanks,\nMaharsh", state="OH", account=na.Account("primary", "operator@example.com", "pw", True))
    assert plain.count("Thanks,") == 1 and "Private investor" not in plain


def test_attachments_are_saved_per_street_with_private_permissions_and_tiny_inline_logos_skipped(hub, tmp_path):
    an = hub.an
    pdf = an.Attachment("offer terms.pdf", "application/pdf", 20, data=b"%PDF fake")
    logo = an.Attachment("logo.png", "image/png", 3_000, inline=True, data=b"png")
    m = inb(hub, "x", uid=44, attachments=[pdf, logo, an.Attachment("nodata.pdf", "application/pdf", 10)])
    saved = hub.mh.save_attachments([m], "4357 W Philadelphia St", root=tmp_path / "att")
    assert [p.name for p in saved] == ["44_offer_terms.pdf"] and saved[0].parent.name == "4357-w-philadelphia-st"
    assert saved[0].read_bytes() == b"%PDF fake" and oct(saved[0].stat().st_mode & 0o777) == "0o600"
    assert hub.mh.ATTACH_ROOT == ROOT / "data" / "attachments"
    assert "data/attachments/" in (ROOT / ".gitignore").read_text()


# ---------------------------------------------------------------------------------------------------------------------------------
# the daemon hook and guards
# ---------------------------------------------------------------------------------------------------------------------------------
def test_the_daemon_starts_the_engine_every_three_minutes_inside_poll_hours_unless_disabled(hub, monkeypatch):
    na = hub.na
    started = []
    monkeypatch.setattr(na.subprocess, "Popen", lambda cmd, **kw: started.append(cmd))
    na.AUTO_NEG_ENABLED = True
    st = na.load_state()
    assert na.tick_auto_negotiator(MON_10, st) == "started" and started[0][1].endswith("mail_hub.py") and started[0][2:] == ["--auto-run"]
    assert na.tick_auto_negotiator(MON_10 + timedelta(minutes=2), na.load_state()) is None and len(started) == 1
    assert na.tick_auto_negotiator(MON_10 + timedelta(minutes=4), na.load_state()) == "started" and len(started) == 2
    assert na.tick_auto_negotiator(datetime(2026, 11, 30, 22, 0, tzinfo=ET), na.load_state()) is None
    assert na.tick_auto_negotiator(datetime(2026, 11, 30, 7, 0, tzinfo=ET), na.load_state()) is None
    na.atomic_write_json(hub.an.control_path(), {"enabled": False})
    assert na.tick_auto_negotiator(MON_10 + timedelta(hours=1), na.load_state()) is None and len(started) == 2
    na.atomic_write_json(hub.an.control_path(), {"enabled": True})
    monkeypatch.setattr(na.subprocess, "Popen", lambda *a, **k: (_ for _ in ()).throw(OSError("no fork")))
    assert na.tick_auto_negotiator(MON_10 + timedelta(hours=2), na.load_state()) == "failed"             # a crash never stops the sender


def test_one_cycle_runs_the_hook(hub):
    import inspect
    assert 'out["auto_negotiator"] = tick_auto_negotiator(now, st)' in inspect.getsource(hub.na.one_cycle)


def test_zero_model_calls_and_the_hub_never_uses_a_paid_api(hub):
    # the shadow / live engine makes no model call of its own; only engine/ai_negotiator.py (mode full_autonomous) reaches the API, through engine/anthropic_client.py
    for path in (ROOT / "engine" / "auto_negotiator.py", ROOT / "scripts" / "mail_hub.py"):
        src = path.read_text()
        for banned in ("openai", "api.claude", "ANTHROPIC_API_KEY", "requests.post(", "urllib.request", "subprocess", "messages.create", "api.anthropic.com"):
            assert banned not in src, (path.name, banned)
    assert "anthropic" not in (ROOT / "engine" / "auto_negotiator.py").read_text().replace("ai_negotiator", "")


def test_commit_sent_takes_the_log_lock(hub):
    import inspect
    assert 'with file_lock("log")' in inspect.getsource(hub.na._append_log) and "_append_log(" in inspect.getsource(hub.na.commit_sent)
