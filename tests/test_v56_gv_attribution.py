"""v5.6 item 15: a Voice text that names no house is looked up in our own Voice texts (Gmail Sent, To: ...@txt.voice.google.com) and in the agent
phones on file (listing record / e-mail signature) before it is called unattributed."""
from __future__ import annotations

import email as _email
import json

from engine import gv_reply_matcher as gv
from test_national_autopilot import SAT, gv_raw, na  # noqa: F401 - fixtures

BOOK = {"dana@brokerage.example.com": {"street": "2327 Glenside Ave", "subject": "2327 Glenside Ave", "ts": "", "track": "deal", "name": "Dana Rivers"},
        "kim@brokerage.example.com": {"street": "88 Elm St", "subject": "88 Elm St", "ts": "", "track": "deal", "name": "Kim Lowe", "phone": "(614) 555-0177"}}
OUR_RELAY = "12125550001.16145550142.TokenAbc@txt.voice.google.com"


def test_sent_voice_book_ties_the_number_to_the_house_we_named():
    book = gv.sent_voice_book([(OUR_RELAY, "Hi Dana, is 2327 Glenside still available? Photos would help."),
                               ("12125550001.16145550999.Tok@txt.voice.google.com", "Thanks for the info")], BOOK)
    assert list(book) == ["6145550142"] and book["6145550142"][0]["street"] == "2327 Glenside Ave"


def test_attribute_uses_the_fallbacks_only_when_nothing_else_matched():
    calls = []

    def fb():
        calls.append(1)
        return [("sent_voice", {"6145550142": [{"street_key": "x", "street": "2327 Glenside Ave", "to": "dana@brokerage.example.com", "name": ""}]})]

    att = gv.attribute(phone="6145550142", name="", text="Sounds good, call me", phone_book={}, recipients=BOOK, fallbacks=fb)
    assert att.how == "sent_voice" and att.matches[0]["street"] == "2327 Glenside Ave"
    att = gv.attribute(phone="6145550142", name="", text="2327 Glenside is still available", phone_book={}, recipients=BOOK, fallbacks=fb)
    assert att.how == "text" and len(calls) == 1                      # the text named the house: no lookup
    att = gv.attribute(phone="6145550177", name="", text="ok", phone_book={}, recipients=BOOK,
                       fallbacks=[("agent_phone", gv.agent_phone_book(BOOK))])
    assert att.how == "agent_phone" and att.matches[0]["street"] == "88 Elm St"
    assert not gv.attribute(phone="6145550000", name="", text="ok", phone_book={}, recipients=BOOK, fallbacks=fb).attributed


def test_process_voice_links_a_number_from_our_sent_voice_history(na, monkeypatch):  # noqa: F811
    monkeypatch.setattr(na, "HOT_ALERTS", True)
    monkeypatch.setattr(na, "push_hot", lambda **kw: None)
    monkeypatch.setattr(na, "notify_desktop", lambda *a: None)
    monkeypatch.setattr(na, "read_voice_sent", lambda account=None, days=60: [(OUR_RELAY, "Is 2327 Glenside Ave still available?")])
    alerts = []
    hdr = _email.message_from_bytes(gv_raw("Yes, call me today", "<v1@x>", name=None))
    out = na.process_voice(hdr, "Yes, call me today", na.load_state(), BOOK, SAT, lambda s, b: alerts.append((s, b)))
    assert out["how"] == "sent_voice" and out["matches"][0]["street"] == "2327 Glenside Ave"
    assert alerts and "2327 Glenside Ave" in alerts[0][0] and "our own earlier Voice text" in alerts[0][1]
    assert json.loads((na.DROPS / na.VOICE_SENT_FILE).read_text())["phones"]["6145550142"][0]["street"] == "2327 Glenside Ave"
    assert gv.book_from(gv.load(na.GV_PATH)).get("6145550142")               # linked: the next text is recognised by number


def test_an_unreadable_sent_folder_leaves_the_text_unattributed(na, monkeypatch):  # noqa: F811
    monkeypatch.setattr(na, "HOT_ALERTS", False)

    def boom(account=None, days=60):
        raise OSError("imap down")

    monkeypatch.setattr(na, "read_voice_sent", boom)
    hdr = _email.message_from_bytes(gv_raw("ok", "<v2@x>", name=None, num="16145550888"))
    out = na.process_voice(hdr, "ok", na.load_state(), BOOK, SAT, lambda s, b: None)
    assert out["how"] == "" and out["matches"] == []
